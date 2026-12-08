# -*- coding: utf-8 -*-
r"""
updateall - 四平台视频发布面板（抖音 / 快手 / 小红书 / 视频号）

依赖同目录下的 social-auto-upload 环境（.venv\Scripts\sau.exe）
双击 updateall.bat 启动。可多开，窗口标题自动带 #编号。
"""

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import traceback
from datetime import datetime, time, timedelta

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

ROOT = os.path.dirname(os.path.abspath(__file__))
SAU = os.path.join(ROOT, ".venv", "Scripts", "sau.exe")
CONFIG = os.path.join(ROOT, "updateall_config.json")
RUNTIME = os.path.join(ROOT, "runtime")
ERRLOG = os.path.join(ROOT, "updateall_error.log")

VIDEO_EXT = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".wmv", ".ts")

PLATFORMS = [
    ("douyin", "抖音"),
    ("kuaishou", "快手"),
    ("xiaohongshu", "小红书"),
    ("tencent", "视频号"),
]

# 时段 -> 整点（24 小时制）
SLOTS = [
    ("起床", "06:00"),
    ("早晨", "08:00"),
    ("上午", "10:00"),
    ("中午", "12:00"),
    ("午后", "14:00"),
    ("下午", "16:00"),
    ("傍晚", "18:00"),
    ("晚上", "20:00"),
    ("睡前", "22:00"),
    ("凌晨", "00:00"),
]

TAGS_INI = os.path.join(ROOT, "tags.ini")
LOGDIR = os.path.join(ROOT, "logs")
JOB_TIMEOUT = 900  # 单个平台任务最长等待秒数，超时强杀并继续下一个

# 匹配 loguru 等输出里的 ANSI 颜色转义，如 \x1b[38;2;112;172;222m ... \x1b[0m
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")

# 首次生 tags.ini 时的默认标签（泛财经 / 量化交易 / 投资理财）
DEFAULT_TAGS = [
    "财经", "投资理财", "量化交易", "股票", "A股",
    "基金", "指数投资", "资产配置", "复利", "财富管理",
    "价值投资", "趋势交易", "交易策略", "风险控制", "回测",
    "金融知识", "理财入门", "投资心态", "宏观经济", "个人理财",
]

FONT = ("Microsoft YaHei UI", 9)
FONT_T = ("Microsoft YaHei UI", 13, "bold")
FONT_LOG = ("Microsoft YaHei UI", 9)

COLOR_GRAY = "#888888"
COLOR_BLUE = "#1a6fb5"
COLOR_GREEN = "#1e8e3e"
COLOR_RED = "#c5221f"


# ================================================================ 小工具
def strip_ansi(text):
    """去掉终端颜色转义，避免日志窗口出现 [38;2;112;172;222m 这类乱码。"""
    return ANSI_RE.sub("", text or "")


def ensure_tags_ini():
    """tags.ini 不存在时自动生成一份默认标签。"""
    if os.path.exists(TAGS_INI):
        return
    try:
        with open(TAGS_INI, "w", encoding="utf-8") as f:
            f.write("# 每行一个标签；以 # 开头的行是注释\n")
            for t in DEFAULT_TAGS:
                f.write(t + "\n")
    except OSError:
        pass


def load_tags():
    """读取 tags.ini，每行一个标签，忽略空行和 # 注释。"""
    ensure_tags_ini()
    out = []
    try:
        with open(TAGS_INI, encoding="utf-8-sig") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#"):
                    out.append(s)
    except OSError:
        pass
    return out


def save_tags(tags):
    try:
        with open(TAGS_INI, "w", encoding="utf-8") as f:
            f.write("# 每行一个标签；以 # 开头的行是注释\n")
            for t in tags:
                f.write(t + "\n")
        return True
    except OSError:
        return False


def platform_log_path(platform):
    """返回该平台最近的日志文件路径，找不到就返回 logs 目录。"""
    names = {
        "douyin": ["douyin.log"],
        "kuaishou": ["kuaishou.log"],
        "xiaohongshu": ["xiaohongshu.log", "xhs.log"],
        "tencent": ["tencent.log"],
    }.get(platform, [])
    best = None
    for n in names:
        p = os.path.join(LOGDIR, n)
        if os.path.exists(p) and (best is None or os.path.getmtime(p) > os.path.getmtime(best)):
            best = p
    return best or LOGDIR


# ================================================================ 多开编号
def _pid_alive(pid):
    """判断某个进程是否还活着。"""
    if not pid or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return bool(ok) and code.value == STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def acquire_instance():
    """扫描兄弟实例，回收失效编号，返回 (编号, 锁文件路径)。"""
    os.makedirs(RUNTIME, exist_ok=True)
    used = []
    for name in os.listdir(RUNTIME):
        m = re.match(r"^inst_(\d+)\.lock$", name)
        if not m:
            continue
        path = os.path.join(RUNTIME, name)
        pid = 0
        try:
            with open(path) as f:
                pid = int((f.read() or "0").strip())
        except Exception:
            pid = 0
        if _pid_alive(pid):
            used.append(int(m.group(1)))
        else:
            try:
                os.remove(path)
            except OSError:
                pass
    idx = (max(used) + 1) if used else 1
    path = os.path.join(RUNTIME, "inst_%d.lock" % idx)
    try:
        with open(path, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return idx, path


def release_instance(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


# ================================================================ 时间计算
def compute_times(slot_names, delay_days, now=None):
    """把时段换算成具体发布时间点（延迟 N 天后的整点，已过期则顺延一天）。"""
    now = now or datetime.now()
    base = (now + timedelta(days=int(delay_days))).date()
    table = dict(SLOTS)
    out = []
    for name in slot_names:
        if name not in table:
            continue
        h, m = [int(x) for x in table[name].split(":")]
        dt = datetime.combine(base, time(h, m))
        if dt <= now:
            dt += timedelta(days=1)
        out.append(dt)
    return sorted(out)


def assign_times(videos, times):
    """视频依次分配到时间点，时间点用完则整体顺延一天。"""
    if not times:
        return [(v, None) for v in videos]
    n = len(times)
    jobs = []
    for i, v in enumerate(videos):
        t = times[i % n] + timedelta(days=i // n)
        jobs.append((v, t))
    return jobs


# ================================================================ 主界面
class App:
    def __init__(self, root, instance=1, lock_path=None):
        self.root = root
        self.instance = instance
        self.lock_path = lock_path
        self.root.title("四平台视频发布 #%d · 抖音 / 快手 / 小红书 / 视频号" % instance)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        try:
            sc = self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            sc = 1.0
        sc = sc if sc > 0.5 else 1.0
        w = min(1180, int(sw / sc * 0.94))
        h = min(800, int(sh / sc * 0.90))
        self.root.geometry("%dx%d" % (w, h))
        self.root.minsize(1000, 660)

        self.ui_queue = queue.Queue()
        self.running = False
        self.proc = None
        self.stop_flag = False
        self.timed_out = False
        self.log_file = None
        self._file_lock = threading.Lock()

        self.var_platform = {k: tk.BooleanVar(value=True) for k, _ in PLATFORMS}
        self.var_account = tk.StringVar(value="main")
        self.var_dir = tk.StringVar()
        self.var_title = tk.StringVar()
        self.var_desc = tk.StringVar()
        self.var_tags = tk.StringVar()
        self.var_mode = tk.StringVar(value="now")
        self.var_delay = tk.IntVar(value=1)
        self.var_slot = tk.StringVar(value="上午")
        self.var_headed = tk.BooleanVar(value=False)
        self.var_debug = tk.BooleanVar(value=False)
        self.slot_buttons = []
        self.status_labels = {}
        self.tag_check_cols = 2
        self.file_names = []
        self.file_paths = []

        ensure_tags_ini()

        self._build()
        self._load_config()
        self._refresh_preview()
        self._bind_autosave()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(120, self._drain_log)
        self.log_line("窗口 #%d 已启动，工作目录 %s" % (instance, ROOT), "dim")

    # ------------------------------------------------------------ 布局
    def _build(self):
        self.root.columnconfigure(0, weight=3)
        self.root.columnconfigure(1, weight=2)
        self.root.rowconfigure(0, weight=1)

        left = ttk.Frame(self.root)
        left.grid(row=0, column=0, sticky="nsew", padx=(12, 6), pady=(8, 6))

        right = ttk.Frame(self.root)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 12), pady=(8, 6))

        # ---------------- 左侧：标题
        head = ttk.Frame(left)
        head.pack(fill="x")
        ttk.Label(head, text="四平台视频发布", font=FONT_T).pack(side="left")
        ttk.Label(head, text="勾平台 → 选视频 → 选时间 → 开始发布", font=FONT,
                  foreground=COLOR_GRAY).pack(side="left", padx=10)

        # ---------------- 左侧：视频（最后 pack，占满剩余空间）
        vbox = ttk.LabelFrame(left, text=" 视频 ")

        row = ttk.Frame(vbox)
        row.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(row, text="目录").pack(side="left")
        ttk.Entry(row, textvariable=self.var_dir).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(row, text="浏览…", command=self.pick_dir, width=8).pack(side="left")
        ttk.Button(row, text="重扫", command=self.scan_dir, width=6).pack(side="left", padx=4)

        mid = ttk.Frame(vbox)
        mid.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        # 文件列表：Treeview 多列控件（文件名 / 大小(m) / 更新时间），支持多选
        self.tree = ttk.Treeview(mid, columns=("size", "mtime"), show="tree headings",
                                 selectmode="extended", height=8)
        self.tree.heading("#0", text="文件名")
        self.tree.heading("size", text="大小 (m)")
        self.tree.heading("mtime", text="更新时间")
        self.tree.column("#0", width=300, anchor="w")
        self.tree.column("size", width=90, anchor="w")
        self.tree.column("mtime", width=150, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        sb.pack(side="left", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_tree_select(e))

        side = ttk.Frame(mid)
        side.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(side, text="全选", command=self._tree_select_all, width=7).pack(pady=1)
        ttk.Button(side, text="清选择", command=self._tree_clear_selection, width=7).pack(pady=1)
        ttk.Button(side, text="加文件", command=self.add_files, width=7).pack(pady=1)
        ttk.Button(side, text="清列表", command=self.clear_list, width=7).pack(pady=1)

        self.lbl_count = ttk.Label(vbox, text="未选择目录", font=FONT, foreground=COLOR_GRAY)
        self.lbl_count.pack(anchor="w", padx=12, pady=(0, 8))

        # ---------------- 左侧：文案
        self.tbox = tbox = ttk.LabelFrame(left, text=" 文案 ")
        tbox.columnconfigure(1, weight=1)
        ttk.Label(tbox, text="标题").grid(row=0, column=0, sticky="w", padx=10, pady=3)
        ttk.Entry(tbox, textvariable=self.var_title).grid(row=0, column=1, sticky="ew", pady=3, padx=(0, 10))
        ttk.Label(tbox, text="简介").grid(row=1, column=0, sticky="w", padx=10, pady=3)
        ttk.Entry(tbox, textvariable=self.var_desc).grid(row=1, column=1, sticky="ew", pady=3, padx=(0, 10))
        ttk.Label(tbox, text="标签").grid(row=2, column=0, sticky="w", padx=10, pady=3)
        ttk.Entry(tbox, textvariable=self.var_tags, state="readonly").grid(row=2, column=1, sticky="ew", pady=3, padx=(0, 10))
        ttk.Button(tbox, text="选择", width=5, command=self.pick_tags).grid(row=2, column=2, sticky="e", padx=(0, 10), pady=3)

        # 勾选区：放在“标签”下面，多选（默认两列；窗口最大化时自动切换为 4 列）
        tag_checks = ttk.Frame(tbox)
        tag_checks.grid(row=3, column=0, columnspan=3, sticky="ew", padx=10, pady=(0, 2))
        tag_checks.columnconfigure(0, weight=1)
        tag_checks.columnconfigure(1, weight=1)
        tag_checks.columnconfigure(2, weight=1)
        self.tag_checks_frame = tag_checks
        self.tag_checks = {}
        self._rebuild_tag_checks(2)
        self.tag_checks_frame.bind("<Configure>", self._on_tag_checks_configure)
        self.root.bind("<Configure>", self._on_tag_checks_configure)

        # 编辑按钮：放到勾选区域最下面，靠右
        tag_actions = ttk.Frame(tbox)
        tag_actions.grid(row=4, column=0, columnspan=3, sticky="e", padx=10, pady=(0, 0))
        self.btn_edit_tags = ttk.Button(tag_actions, text="编辑", command=self.edit_tags, width=5)
        self.btn_edit_tags.grid(row=0, column=0, sticky="e")
        tbox.rowconfigure(5, minsize=4)
        self._update_tbox_title()

        # ---------------- 左侧：发布区域（平台 + 时间）
        sbox = ttk.LabelFrame(left, text=" 发布 ")

        prow = ttk.Frame(sbox)
        prow.pack(fill="x", padx=10, pady=(8, 2))
        ttk.Label(prow, text="平台", font=FONT).pack(side="left", padx=(0, 6))
        for key, label in PLATFORMS:
            ttk.Checkbutton(prow, text=label, variable=self.var_platform[key]).pack(side="left", padx=(0, 8))
        ttk.Label(prow, text="账号").pack(side="left", padx=(16, 4))
        ttk.Entry(prow, textvariable=self.var_account, width=10).pack(side="left")

        trow = ttk.Frame(sbox)
        trow.pack(fill="x", padx=10, pady=(2, 2))
        ttk.Radiobutton(trow, text="立即发布", value="now", variable=self.var_mode,
                        command=self._refresh_preview).pack(side="left")
        ttk.Radiobutton(trow, text="定时发布", value="schedule", variable=self.var_mode,
                        command=self._refresh_preview).pack(side="left", padx=(16, 0))
        ttk.Label(trow, text="延迟").pack(side="left", padx=(16, 4))
        self.spin_delay = ttk.Spinbox(trow, from_=1, to=15, width=4, justify="center",
                                      textvariable=self.var_delay, command=self._refresh_preview)
        self.spin_delay.pack(side="left")
        ttk.Label(trow, text="天后").pack(side="left", padx=4)
        ttk.Checkbutton(trow, text="显示浏览器", variable=self.var_headed).pack(side="left", padx=(20, 0))

        srow = ttk.Frame(sbox)
        srow.pack(fill="x", padx=10, pady=(2, 2))
        ttk.Label(srow, text="时段").pack(side="left", padx=(0, 6))
        grid = ttk.Frame(srow)
        grid.pack(side="left")
        for i, (name, hhmm) in enumerate(SLOTS):
            rb = ttk.Radiobutton(grid, text="%s %s" % (name, hhmm), value=name,
                                 variable=self.var_slot, command=self._refresh_preview)
            rb.grid(row=i // 5, column=i % 5, sticky="w", padx=(0, 8), pady=1)
            self.slot_buttons.append(rb)

        self.lbl_preview = ttk.Label(sbox, text="", font=FONT, foreground=COLOR_BLUE, wraplength=700)
        self.lbl_preview.pack(anchor="w", padx=12, pady=(4, 8))

        # ---------------- 左侧：操作
        abox = ttk.Frame(left)
        self.btn_run = ttk.Button(abox, text="开始发布", command=self.start, width=12)
        self.btn_run.pack(side="left")
        self.btn_stop = ttk.Button(abox, text="停止", command=self.stop, width=7, state="disabled")
        self.btn_stop.pack(side="left", padx=8)
        self.prog = ttk.Progressbar(abox, mode="determinate", maximum=100)
        self.prog.pack(side="left", fill="x", expand=True, padx=8)
        self.lbl_prog = ttk.Label(abox, text="就绪", width=12)
        self.lbl_prog.pack(side="left")

        # ---------------- 右侧：平台状态
        stbox = ttk.LabelFrame(right, text=" 发布情况 ")
        # 先占住底部固定区域，剩下的空间全部给视频列表，避免小屏幕时按钮被挤出窗口
        abox.pack(side="bottom", fill="x", pady=(6, 6))
        sbox.pack(side="bottom", fill="x", pady=(0, 6))
        tbox.pack(side="bottom", fill="x", pady=(0, 0))
        vbox.pack(fill="both", expand=True, pady=(8, 8))
        stbox.pack(fill="x")
        stbox.columnconfigure(1, weight=1)
        for i, (key, label) in enumerate(PLATFORMS):
            ttk.Label(stbox, text=label, font=FONT).grid(row=i, column=0, sticky="w", padx=(12, 6), pady=3)
            lb = ttk.Label(stbox, text="待发布", font=FONT, foreground=COLOR_GRAY)
            lb.grid(row=i, column=1, sticky="w", pady=3)
            self.status_labels[key] = lb
        ttk.Frame(stbox, height=6).grid(row=4, column=0)

        # ---------------- 右侧：日志
        lbox = ttk.LabelFrame(right, text=" 运行日志 ")
        lbox.pack(fill="both", expand=True, pady=(8, 0))
        self.log = tk.Text(lbox, height=20, font=FONT_LOG, bg="#141414", fg="#d0d0d0",
                           insertbackground="#d0d0d0", borderwidth=0, wrap="word")
        self.log.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        lsb = ttk.Scrollbar(lbox, orient="vertical", command=self.log.yview)
        lsb.pack(side="left", fill="y", padx=(0, 8), pady=8)
        self.log.config(yscrollcommand=lsb.set)
        self.log.tag_config("ok", foreground="#5fd75f")
        self.log.tag_config("err", foreground="#ff6b6b")
        self.log.tag_config("info", foreground="#7cc4ff")
        self.log.tag_config("dim", foreground="#8a8a8a")

        self.var_mode.trace_add("write", lambda *a: self._refresh_preview())
        self.var_delay.trace_add("write", lambda *a: self._refresh_preview())
        self.var_slot.trace_add("write", lambda *a: self._refresh_preview())

    # ------------------------------------------------------------ 自动保存
    def _bind_autosave(self):
        for v in self.var_platform.values():
            v.trace_add("write", lambda *a: self._save_config())
        self.var_tags.trace_add("write", lambda *a: (self._sync_tag_checks(), self._update_tbox_title()))

    # ------------------------------------------------------------ 标签（tags.ini）
    def _selected_tags(self):
        return [t.strip() for t in self.var_tags.get().split(",") if t.strip()]

    def _sync_tag_checks(self):
        """把勾选状态同步回 var_tags（勾选/取消勾选时由 _on_tag_check 驱动，配置加载时也走这里）。"""
        checks = getattr(self, "tag_checks", None)
        if not checks:
            return
        chosen = set(self._selected_tags())
        for t, v in checks.items():
            v.set(t in chosen)

    def _on_tag_check(self, tag, var):
        """勾选变化实时写入 var_tags -> 编辑框（readonly Entry）与标题提示都跟着刷新的“实时更新”。"""
        chosen = [t for t, v in self.tag_checks.items() if v.get()]
        self.var_tags.set(",".join(chosen))
        self._save_config()

    def _rebuild_tag_checks(self, cols=None):
        """（重新）生成勾选区；cols 为每列数量，不传则沿用当前设置。tags.ini 保存后调用，实现“保存→界面更新”。"""
        if cols is None:
            cols = getattr(self, "tag_check_cols", 2)
        frame = getattr(self, "tag_checks_frame", None)
        if frame is None:
            return
        for w in list(frame.winfo_children()):
            w.destroy()
        self.tag_checks = {}
        for i, tag_name in enumerate(load_tags()):
            row, col = divmod(i, cols)
            var = tk.BooleanVar(value=tag_name in self._selected_tags())
            self.tag_checks[tag_name] = var
            cb = ttk.Checkbutton(frame, text=tag_name, variable=var, command=lambda tn=tag_name, v=var: self._on_tag_check(tn, v))
            cb.grid(row=row, column=col, sticky="w", padx=(0, 24), pady=2)
        self.tag_check_cols = cols
        self._sync_tag_checks()

    def _is_window_zoomed(self):
        try:
            return str(self.root.state()) == "zoomed"
        except Exception:
            return False

    def _on_tag_checks_configure(self, event=None):
        """窗口最大化时标签勾选区可改为 4 列（恢复窗口后回到 2 列）。"""
        cols = 4 if self._is_window_zoomed() else 2
        if cols != getattr(self, "tag_check_cols", 2):
            self._rebuild_tag_checks(cols)

    def _update_tbox_title(self):
        if not getattr(self, "tbox", None):
            return
        chosen = len(self._selected_tags())
        self.tbox.config(
            text=" 文案（标题必填；已选标签 %d 个，来自 tags.ini；话题写简介里，如 #投资） " % chosen
        )

    def _refresh_tag_checks(self):
        """tags.ini 保存后，把勾选区按最新标签列表整体刷新（保持当前列数与勾选状态）。"""
        self._rebuild_tag_checks()

    def _open_tags_ini(self):
        ensure_tags_ini()
        try:
            os.startfile(TAGS_INI)
        except Exception:
            messagebox.showinfo("标签文件", TAGS_INI)

    def edit_tags(self):
        """弹出文本框直接编辑 tags.ini（每行一个标签）。"""
        ensure_tags_ini()
        win = tk.Toplevel(self.root)
        win.title("编辑 tags.ini · 每行一个标签")
        win.transient(self.root)
        win.grab_set()
        win.geometry("420x460")

        ttk.Label(win, text="每行一个标签，保存后立即生效（%s）" % TAGS_INI,
                  foreground=COLOR_GRAY).pack(anchor="w", padx=12, pady=(10, 4))
        txt = tk.Text(win, font=FONT, wrap="none", borderwidth=1, relief="solid")
        txt.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        txt.insert("1.0", "\n".join(load_tags()))
        sb = ttk.Scrollbar(txt, orient="vertical", command=txt.yview)
        sb.pack(side="right", fill="y")
        txt.config(yscrollcommand=sb.set)

        def do_save():
            raw = txt.get("1.0", "end").splitlines()
            tags = []
            for line in raw:
                s = line.strip()
                if s and not s.startswith("#") and s not in tags:
                    tags.append(s)
            if not tags:
                messagebox.showwarning("提示", "至少保留一个标签", parent=win)
                return
            if save_tags(tags):
                win.destroy()
                self._refresh_tag_checks()
                messagebox.showinfo("已保存", "tags.ini 已更新，共 %d 个标签" % len(tags))
            else:
                messagebox.showerror("保存失败", "无法写入 %s" % TAGS_INI, parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(bar, text="保存", command=do_save, width=10).pack(side="right")
        ttk.Button(bar, text="取消", command=win.destroy, width=8).pack(side="right", padx=8)

    def pick_tags(self):
        """弹出多选窗口，从 tags.ini 里勾选本次要用的标签。"""
        tags = load_tags()
        if not tags:
            if messagebox.askyesno("标签为空", "tags.ini 里还没有标签，现在编辑？"):
                self.edit_tags()
            return
        cur = set(self._selected_tags())

        win = tk.Toplevel(self.root)
        win.title("选择标签 · tags.ini 共 %d 个" % len(tags))
        win.transient(self.root)
        win.grab_set()
        win.geometry("440x430")
        win.minsize(360, 320)

        wrap = ttk.Frame(win)
        wrap.pack(fill="both", expand=True, padx=10, pady=(10, 6))
        canvas = tk.Canvas(wrap, highlightthickness=0, borderwidth=0)
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")
        ttk.Label(inner, text="（可多选；只选本批视频真正相关的 3-6 个效果更好）",
                  foreground=COLOR_GRAY).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))

        vars_ = []
        for i, name in enumerate(tags):
            var = tk.BooleanVar(value=name in cur)
            vars_.append(var)
            ttk.Checkbutton(inner, text=name, variable=var).grid(
                row=1 + i // 2, column=i % 2, sticky="w", padx=(0, 24), pady=2)

        def on_wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")

        canvas.bind_all("<MouseWheel>", on_wheel)

        def cleanup(_e=None):
            try:
                canvas.unbind_all("<MouseWheel>")
            except Exception:
                pass
            win.destroy()

        def do_ok():
            chosen = [t for t, v in zip(tags, vars_) if v.get()]
            self.var_tags.set(",".join(chosen))
            self._save_config()
            cleanup()

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(bar, text="全选", width=6,
                   command=lambda: [v.set(True) for v in vars_]).pack(side="left")
        ttk.Button(bar, text="清空", width=6,
                   command=lambda: [v.set(False) for v in vars_]).pack(side="left", padx=6)
        ttk.Button(bar, text="打开 tags.ini", command=self._open_tags_ini).pack(side="left", padx=6)
        ttk.Button(bar, text="取消", width=7, command=cleanup).pack(side="right")
        ttk.Button(bar, text="确定", width=7, command=do_ok).pack(side="right", padx=8)
        win.protocol("WM_DELETE_WINDOW", cleanup)

    # ------------------------------------------------------------ 文件
    def pick_dir(self):
        d = filedialog.askdirectory(title="选择视频所在目录", initialdir=self.var_dir.get() or ROOT)
        if d:
            self.var_dir.set(d)
            self.scan_dir()

    def scan_dir(self):
        d = self.var_dir.get().strip()
        if not d or not os.path.isdir(d):
            messagebox.showwarning("提示", "请先选择一个有效的视频目录")
            return
        items = list(self.tree.get_children(""))
        if items:
            self.tree.delete(*items)
        try:
            names = sorted(os.listdir(d))
        except OSError as e:
            messagebox.showerror("读取失败", str(e))
            return
        files = [n for n in names
                 if n.lower().endswith(VIDEO_EXT) and os.path.isfile(os.path.join(d, n))]
        self.file_names = files
        self.file_paths = [os.path.join(d, n) for n in files]
        for n in files:
            self.tree.insert("", "end", text=n, values=self._format_tree_item(d, n))
        if files:
            self.tree.selection_set(list(self.tree.get_children(""))[0])
            self._apply_default_meta_from_selection()
        self.lbl_count.config(text="目录内共 %d 个视频" % len(files) if files else "该目录下没有视频文件")
        self._refresh_preview()

    def _format_tree_item(self, d, n):
        """文件大小（MB，数字+m）+ 文件更新时间。"""
        size_mb = 0.0
        mtime_str = "-"
        p = os.path.join(d, n)
        if os.path.isfile(p):
            size_mb = os.path.getsize(p) / 1024.0 / 1024.0
            mtime_str = datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M")
        return (f"{size_mb:.1f}m", mtime_str)

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择视频文件",
            initialdir=self.var_dir.get() or ROOT,
            filetypes=[("视频文件", " ".join("*" + e for e in VIDEO_EXT)), ("所有文件", "*.*")],
        )
        if not paths:
            return
        d = os.path.dirname(paths[0])
        self.var_dir.set(d)
        existing = list(self.file_names)
        for p in paths:
            if os.path.dirname(p) != d:
                messagebox.showwarning("提示", "请选择同一目录下的视频，或分别添加")
                continue
            n = os.path.basename(p)
            if n not in existing:
                existing.append(n)
        self.file_names = existing
        self.file_paths = [os.path.join(d, n) for n in existing]
        items = list(self.tree.get_children(""))
        if items:
            self.tree.delete(*items)
        for n in existing:
            self.tree.insert("", "end", text=n, values=self._format_tree_item(d, n))
        if existing:
            self.tree.selection_set(list(self.tree.get_children(""))[0])
            self._apply_default_meta_from_selection()
        self.lbl_count.config(text="列表共 %d 个视频" % len(existing))
        self._refresh_preview()

    def clear_list(self):
        items = list(self.tree.get_children(""))
        if items:
            self.tree.delete(*items)
        self.file_names = []
        self.file_paths = []
        self.lbl_count.config(text="列表已清空")
        self._refresh_preview()

    def _on_tree_select(self, event=None):
        # 单击文件列表某一行 -> 用该文件标题覆盖填入文案的“标题”和“简介”
        videos = self.selected_videos()
        if videos:
            base = os.path.splitext(os.path.basename(videos[0]))[0]
            self.var_title.set(base)
            self.var_desc.set(base)
        self._refresh_preview()

    def _tree_select_all(self):
        items = list(self.tree.get_children(""))
        if items:
            self.tree.selection_set(*items)

    def _tree_clear_selection(self):
        for iid in list(self.tree.get_children("")):
            self.tree.selection_remove(iid)

    def _apply_default_meta_from_selection(self):
        """选中视频文件时，标题/简介默认读取文件名（不含后缀）。"""
        videos = self.selected_videos()
        if not videos:
            return
        base = os.path.splitext(os.path.basename(videos[0]))[0]
        if not self.var_title.get().strip():
            self.var_title.set(base)
        if not self.var_desc.get().strip():
            self.var_desc.set(base)

    def selected_videos(self):
        """返回当前勾选的视频文件路径列表（未勾选时返回空，发布前会拦截）。"""
        out = []
        sel = self.tree.selection()
        for iid in sel:
            try:
                pos = int(self.tree.index(iid))
            except Exception:
                continue
            if 0 <= pos < len(self.file_paths):
                p = self.file_paths[pos]
                if os.path.isfile(p):
                    out.append(p)
        return out

    # ------------------------------------------------------------ 预览
    def checked_platforms(self):
        return [k for k, _ in PLATFORMS if self.var_platform[k].get()]

    def _refresh_preview(self):
        sched_on = self.var_mode.get() == "schedule"
        state = "normal" if sched_on else "disabled"
        for w in [self.spin_delay] + self.slot_buttons:
            try:
                w.config(state=state)
            except Exception:
                pass

        if not sched_on:
            txt = "将立即发布"
        else:
            try:
                delay = int(self.var_delay.get())
            except Exception:
                delay = 1
            ts = compute_times([self.var_slot.get()], delay)
            txt = "定时到 %s" % (ts[0].strftime("%Y-%m-%d %H:%M") if ts else "-")

        parts = [txt]
        videos = self.selected_videos()
        if videos:
            parts.append("视频 %d 个" % len(videos))
        plats = self.checked_platforms()
        if plats:
            names = dict(PLATFORMS)
            parts.append("平台 " + "/".join(names[p] for p in plats))
        self.lbl_preview.config(text="    |    ".join(parts))

    # ------------------------------------------------------------ 日志/状态
    def log_line(self, text, tag=None):
        text = strip_ansi(text)
        self.ui_queue.put(("log", text, tag))
        self._append_file(text)

    def _append_file(self, text):
        """每条日志同时落盘，出问题时能翻文件查。"""
        if not self.log_file:
            return
        try:
            with self._file_lock:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(datetime.now().strftime("%H:%M:%S") + " " + text + "\n")
        except OSError:
            pass

    def _drain_log(self):
        """主线程统一消费队列，线程里绝不直接碰控件。"""
        try:
            while True:
                item = self.ui_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    _, text, tag = item
                    self.log.insert("end", strip_ansi(text) + "\n", tag or ())
                    self.log.see("end")
                elif kind == "status":
                    _, platform, text, color = item
                    lb = self.status_labels.get(platform)
                    if lb:
                        lb.config(text=text, foreground=color)
                elif kind == "prog":
                    _, value, text = item
                    self.prog.config(value=value)
                    self.lbl_prog.config(text=text)
                elif kind == "done":
                    self.btn_run.config(state="normal")
                    self.btn_stop.config(state="disabled")
        except queue.Empty:
            pass
        self.root.after(120, self._drain_log)

    def _set_status(self, platform, text, color):
        self.ui_queue.put(("status", platform, text, color))

    # ------------------------------------------------------------ 发布
    def start(self):
        if self.running:
            return
        if not os.path.exists(SAU):
            messagebox.showerror("环境缺失", "没有找到 %s\n请确认 .venv 仍然存在。" % SAU)
            return
        plats = self.checked_platforms()
        if not plats:
            messagebox.showwarning("提示", "请至少勾选一个平台")
            return
        videos = self.selected_videos()
        if not videos:
            messagebox.showwarning("提示", "请选择目录并选中要发布的视频")
            return
        for v in videos:
            if not os.path.isfile(v):
                messagebox.showerror("文件不存在", v)
                return

        title = self.var_title.get().strip()
        desc = self.var_desc.get().strip()
        tags = self.var_tags.get().strip()

        if self.var_mode.get() == "schedule":
            try:
                delay = int(self.var_delay.get())
            except Exception:
                messagebox.showwarning("提示", "延迟天数需要是 1-15 的整数")
                return
            if not (1 <= delay <= 15):
                messagebox.showwarning("提示", "延迟天数需要是 1-15 的整数")
                return
            times = compute_times([self.var_slot.get()], delay)
        else:
            times = []

        jobs = []
        for video, when in assign_times(videos, times):
            for p in plats:
                jobs.append({
                    "platform": p,
                    "video": video,
                    "schedule": when.strftime("%Y-%m-%d %H:%M") if when else None,
                    "title": title or os.path.splitext(os.path.basename(video))[0],
                    "desc": desc,
                    "tags": tags,
                })

        names = dict(PLATFORMS)
        summary = "共 %d 个发布任务：\n\n" % len(jobs) + "\n".join(
            "· %s  %s  %s" % (names[j["platform"]], os.path.basename(j["video"]),
                              j["schedule"] or "立即") for j in jobs[:12]
        ) + ("\n…" if len(jobs) > 12 else "")
        if not messagebox.askokcancel("确认发布", summary):
            return

        self._save_config()
        self.running = True
        self.stop_flag = False
        self.timed_out = False
        self.job_account = self.var_account.get().strip() or "main"
        self.job_headed = bool(self.var_headed.get())
        self.job_debug = bool(self.var_debug.get())
        # 每次运行单独一个日志文件，便于事后查失败原因
        try:
            os.makedirs(LOGDIR, exist_ok=True)
            self.log_file = os.path.join(
                LOGDIR, "gui_%s_%d.log" % (datetime.now().strftime("%Y%m%d_%H%M%S"), self.instance))
        except OSError:
            self.log_file = None
        self.btn_run.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.prog.config(value=0, maximum=len(jobs))
        self.log.delete("1.0", "end")
        for key, _ in PLATFORMS:
            if key in plats:
                self._set_status(key, "排队中", COLOR_GRAY)
            else:
                self._set_status(key, "本次未选", "#bbbbbb")
        self.log_line("开始执行，共 %d 个任务" % len(jobs), "info")
        if self.log_file:
            self.log_line("本次日志文件：%s" % self.log_file, "dim")
        threading.Thread(target=self._worker, args=(jobs, names), daemon=True).start()

    def _worker(self, jobs, names):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        # 关掉子进程的彩色输出，双保险（GUI 里另有 ANSI 过滤）
        env["NO_COLOR"] = "1"
        env["CLICOLOR"] = "0"
        env["CLICOLOR_FORCE"] = "0"
        env["FORCE_COLOR"] = "0"
        env["TERM"] = "dumb"
        ok = fail = 0
        for i, job in enumerate(jobs, 1):
            if self.stop_flag:
                self.log_line("已停止，剩余任务取消", "err")
                self._set_status(job["platform"], "已停止", COLOR_RED)
                break
            plat = job["platform"]
            self._set_status(plat, "进行中…", COLOR_BLUE)
            self.log_line("[%d/%d] %s · %s" % (i, len(jobs), names[plat],
                                               os.path.basename(job["video"])), "info")
            self._set_prog(i - 1, "%d/%d" % (i, len(jobs)))

            cmd = [SAU, plat, "upload-video",
                   "--account", self.job_account,
                   "--file", job["video"],
                   "--title", job["title"]]
            if job["desc"]:
                cmd += ["--desc", job["desc"]]
            if job["tags"]:
                cmd += ["--tags", job["tags"]]
            if job["schedule"]:
                cmd += ["--schedule", job["schedule"]]
            if getattr(self, "job_headed", False):
                cmd += ["--headed"]
            if getattr(self, "job_debug", False):
                cmd += ["--debug"]

            self.log_line("$ " + " ".join(c if " " not in c else '"%s"' % c for c in cmd[1:]), "dim")
            code = None
            try:
                creationflags = 0x08000000 if os.name == "nt" else 0
                self.timed_out = False
                self.proc = subprocess.Popen(
                    cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    env=env, creationflags=creationflags,
                )
                # 看门狗：卡死在某个平台时强制结束，避免后面的平台永远轮不到
                watchdog = threading.Timer(JOB_TIMEOUT, self._kill_timeout, args=(self.proc,))
                watchdog.daemon = True
                watchdog.start()
                try:
                    for line in self.proc.stdout:
                        line = strip_ansi(line).rstrip()
                        if not line:
                            continue
                        bad = any(k in line for k in ("错误", "失败", "Error", "Traceback", "invalid"))
                        self.log_line("   " + line, "err" if bad else None)
                    code = self.proc.wait()
                finally:
                    watchdog.cancel()
                self.proc = None
                if self.timed_out:
                    fail += 1
                    self._set_status(plat, "超时（%d 分钟）" % (JOB_TIMEOUT // 60), COLOR_RED)
                    self.log_line("   ✗ 超过 %d 分钟没结束，已强制终止" % (JOB_TIMEOUT // 60), "err")
                    self._log_platform_hint(plat)
                elif code == 0:
                    ok += 1
                    self._set_status(plat, "成功 ✓", COLOR_GREEN)
                    self.log_line("   ✓ 完成", "ok")
                else:
                    fail += 1
                    self._set_status(plat, "失败（退出码 %s）" % code, COLOR_RED)
                    self.log_line("   ✗ 失败（退出码 %s）" % code, "err")
                    self._log_platform_hint(plat)
            except Exception as e:
                fail += 1
                self.proc = None
                self._set_status(plat, "调用异常", COLOR_RED)
                self.log_line("   ✗ 调用异常：%s" % e, "err")
                self._log_platform_hint(plat)

        self._set_prog(len(jobs) if not self.stop_flag else 0, "完成")
        self.log_line("全部结束：成功 %d，失败 %d" % (ok, fail), "info")
        if self.log_file:
            self.log_line("完整日志：%s" % self.log_file, "dim")
        self.running = False
        self.ui_queue.put(("done",))

    def _kill_timeout(self, proc):
        if proc and proc.poll() is None:
            self.timed_out = True
            try:
                proc.terminate()
            except Exception:
                pass

    def _log_platform_hint(self, plat):
        """失败时把平台自己的日志路径打出来，方便点开看具体原因。"""
        p = platform_log_path(plat)
        self.log_line("   平台日志：%s" % p, "dim")
        if plat == "douyin":
            self.log_line("   提示：勾选「显示浏览器」再发一次，能看到抖音页面上的具体报错", "dim")

    def _set_prog(self, value, text):
        self.ui_queue.put(("prog", value, text))

    def stop(self):
        self.stop_flag = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.log_line("收到停止指令…", "err")

    # ------------------------------------------------------------ 配置
    def _save_config(self):
        try:
            delay = int(self.var_delay.get())
        except Exception:
            delay = 1
        data = {
            "platforms": {k: v.get() for k, v in self.var_platform.items()},
            "account": self.var_account.get(),
            "dir": self.var_dir.get(),
            "title": self.var_title.get(),
            "desc": self.var_desc.get(),
            "tags": self.var_tags.get(),
            "mode": self.var_mode.get(),
            "delay": delay,
            "slot": self.var_slot.get(),
        }
        try:
            with open(CONFIG, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def _load_config(self):
        if not os.path.exists(CONFIG):
            return
        try:
            with open(CONFIG, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            return
        saved = d.get("platforms") or {}
        for k, v in saved.items():
            if k in self.var_platform:
                self.var_platform[k].set(bool(v))
        if d.get("account"):
            self.var_account.set(d["account"])
        if d.get("dir") and os.path.isdir(d["dir"]):
            self.var_dir.set(d["dir"])
            try:
                self.scan_dir()
            except Exception:
                pass
        for key in ("title", "desc", "tags"):
            if d.get(key):
                getattr(self, "var_" + key).set(d[key])
        if d.get("mode") in ("now", "schedule"):
            self.var_mode.set(d["mode"])
        if isinstance(d.get("delay"), int) and 1 <= d["delay"] <= 15:
            self.var_delay.set(d["delay"])
        if d.get("slot") in dict(SLOTS):
            self.var_slot.set(d["slot"])

    # ------------------------------------------------------------ 关闭
    def on_close(self):
        try:
            self._save_config()
        except Exception:
            pass
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
        except Exception:
            pass
        release_instance(self.lock_path)
        self.root.destroy()


# ================================================================ 启动
def _fatal(message):
    try:
        with open(ERRLOG, "a", encoding="utf-8") as f:
            f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n" + message + "\n\n")
    except Exception:
        pass
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, message[:1500], "updateall 启动失败", 0x10)
        except Exception:
            pass


def main():
    lock_path = None
    try:
        if os.name == "nt":
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
        idx, lock_path = acquire_instance()
        root = tk.Tk()
        try:
            root.tk.call("tk", "scaling", 1.25)
        except Exception:
            pass
        App(root, idx, lock_path)
        root.mainloop()
    except Exception:
        release_instance(lock_path)
        _fatal(traceback.format_exc())


if __name__ == "__main__":
    main()
