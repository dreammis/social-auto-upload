# -*- coding: utf-8 -*-
r"""
updateall - 四平台视频发布面板（抖音 / 快手 / 小红书 / 视频号）

依赖同目录下的 social-auto-upload 环境（.venv\Scripts\sau.exe）
双击 updateall.bat 启动。可多开，窗口标题自动带 #编号。
"""

import calendar
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import traceback
from datetime import date, datetime, time, timedelta

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

ROOT = os.path.dirname(os.path.abspath(__file__))
SAU = os.path.join(ROOT, ".venv", "Scripts", "sau.exe")
CONFIG = os.path.join(ROOT, "updateall_config.json")
RUNTIME = os.path.join(ROOT, "runtime")
ERRLOG = os.path.join(ROOT, "updateall_error.log")

VIDEO_EXT = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".wmv", ".ts")

PLATFORMS = [
    ("douyin", "抖音"),
    ("tencent", "视频号"),
    ("kuaishou", "快手"),
    ("xiaohongshu", "小红书"),
]

# 时段 -> 具体时间（HH:MM；24:00 表示该日次日 00:00）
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
    ("凌晨", "24:00"),
]

TAGS_INI = os.path.join(ROOT, "tags.ini")
LOGDIR = os.path.join(ROOT, "logs")
# 发布历史：{日期: {时段HH:MM: [记录]}}，日历上的数字和“已发时段变灰”都来自这里
HISTORY = os.path.join(RUNTIME, "publish_history.json")
HIST_LOCK = threading.Lock()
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
FONT_LOG = ("Microsoft YaHei UI", 10)

COLOR_GRAY = "#888888"
COLOR_BLUE = "#1a6fb5"
COLOR_GREEN = "#1e8e3e"
COLOR_RED = "#c5221f"

# 账号名会拼进 cookies/<平台>_<账号>.json，保持文件名安全
ACCOUNT_RE = re.compile(r"^[\w\-.]+$", re.UNICODE)


def discover_accounts():
    """从 cookies/ 目录里已有的 <平台>_<账号>.json 推断账号名（首次启动用）。"""
    names = set()
    cookie_dir = os.path.join(ROOT, "cookies")
    try:
        for fn in os.listdir(cookie_dir):
            if not fn.lower().endswith(".json"):
                continue
            for platform, _ in PLATFORMS:
                prefix = platform + "_"
                if fn.startswith(prefix):
                    names.add(fn[len(prefix):-len(".json")])
                    break
    except OSError:
        pass
    return sorted(n for n in names if n)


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
def month_first(y, m, delta=0):
    """y 年 m 月再加 delta 个月，返回那个月的 1 号（用于日历翻页）。"""
    m2 = m + delta
    y2 = y + (m2 - 1) // 12
    m2 = (m2 - 1) % 12 + 1
    return date(y2, m2, 1)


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


def slot_dt(day, hhmm):
    """把「时段 HH:MM」换算成具体时间点；24:00 表示该日次日 00:00。"""
    h, m = [int(x) for x in str(hhmm).split(":")]
    dt = datetime.combine(day, time(min(h, 23), m))
    if h >= 24:
        dt = dt + timedelta(days=1)
    return dt


# ================================================================ 发布历史
def load_history():
    """读取发布历史：{日期: {时段HH:MM: [记录...]}}。"""
    try:
        with open(HISTORY, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_history(data):
    try:
        os.makedirs(RUNTIME, exist_ok=True)
        with open(HISTORY, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def history_add(date_str, hhmm, video, platform, status="pending"):
    """登记一条发布记录，返回 (日期, 时段, 下标)，任务结束后用它回写状态。"""
    with HIST_LOCK:
        data = load_history()
        items = data.setdefault(date_str, {}).setdefault(hhmm, [])
        items.append({
            "video": video,
            "name": os.path.basename(video),
            "platform": platform,
            "status": status,
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        _save_history(data)
        return date_str, hhmm, len(items) - 1


def history_update(key, status):
    """把某条记录改成 ok / fail。key 来自 history_add。"""
    if not key:
        return
    date_str, hhmm, idx = key
    with HIST_LOCK:
        data = load_history()
        try:
            data[date_str][hhmm][idx]["status"] = status
        except (KeyError, IndexError, TypeError):
            return
        _save_history(data)


def day_summary(data, day_str):
    """某天占用情况：(已发/已排的时段集合 HH:MM, 发布成功的视频条数)。

    时段集合包含 ok / pending（已发/正在发，防止重复排期）；
    条数只统计 ok（真正发布成功的），仅勾选时段、排队中都不计数。
    失败、取消的记录不算占用，方便重发。
    """
    slots = set()
    videos = set()
    for hhmm, items in (data.get(day_str) or {}).items():
        for it in items:
            status = it.get("status")
            if status in ("ok", "pending"):
                slots.add(hhmm)
            if status == "ok":
                videos.add(it.get("name") or it.get("video") or "")
    return slots, len(videos)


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
        # 启动即最大化
        try:
            self.root.state("zoomed")
        except Exception:
            pass

        self.ui_queue = queue.Queue()
        self.running = False
        self.proc = None
        self.stop_flag = False
        self.timed_out = False
        self.log_file = None
        self._file_lock = threading.Lock()

        self.var_platform = {k: tk.BooleanVar(value=True) for k, _ in PLATFORMS}
        self.var_account = tk.StringVar(value="main")
        # 账号列表：每个账号对应一套 cookies/<平台>_<账号>.json（登录/发布互不影响）
        self.accounts = discover_accounts() or ["main"]
        if "main" not in self.accounts:
            self.accounts.insert(0, "main")
        self.var_dir = tk.StringVar()
        self.var_title = tk.StringVar()
        self.var_desc = tk.StringVar()
        self.var_tags = tk.StringVar()
        self.var_mode = tk.StringVar(value="now")
        # 今天勾「立即发布」：不排时段，点开始就发
        self.var_now = tk.BooleanVar(value=False)
        # 定时发布：{日期 "YYYY-MM-DD": {时段名, ...}}；点日历某天 → 右侧勾时段
        self.slot_sel = {}
        self.cal_month = date.today().replace(day=1)
        self.cal_date = date.today()
        self.slot_vars = {}
        self.slot_widgets = {}
        self._history = load_history()
        self._sched_visible = False
        self.var_headed = tk.BooleanVar(value=False)
        self.var_debug = tk.BooleanVar(value=False)
        self.status_labels = {}
        self.tag_check_cols = 4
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
        ttk.Label(tbox, text="标题").grid(row=0, column=0, sticky="w", padx=10, pady=1)
        ttk.Entry(tbox, textvariable=self.var_title).grid(row=0, column=1, sticky="ew", pady=1, padx=(0, 10))
        ttk.Label(tbox, text="简介").grid(row=1, column=0, sticky="w", padx=10, pady=1)
        ttk.Entry(tbox, textvariable=self.var_desc).grid(row=1, column=1, sticky="ew", pady=1, padx=(0, 10))
        tbox.rowconfigure(2, minsize=4)
        self._update_tbox_title()

        # ---------------- 左侧：标签选择（独立区域：勾选区 + 编辑；与文案同高矮、左右分布）
        self.tlab = tlab = ttk.LabelFrame(left, text=" 标签选择 ")
        tlab.columnconfigure(1, weight=1)
        ttk.Label(tlab, text="标签").grid(row=0, column=0, sticky="w", padx=10, pady=1)
        tag_edit = tk.Text(tlab, font=("Microsoft YaHei UI", 11), width=30, height=3, wrap="word",
                           relief="solid", borderwidth=1)
        tag_edit.grid(row=0, column=1, sticky="ew", pady=1, padx=(0, 10))
        self.tag_edit = tag_edit
        self.tag_edit = tag_edit
        # 勾选区（_rebuild_tag_checks）即直接编辑口，多选（默认 4 列，窗口最大化时 6 列；行距压到最小）
        tag_checks = ttk.Frame(tlab)
        tag_checks.grid(row=0, column=2, columnspan=3, sticky="w", padx=10, pady=(0, 2))
        for c in range(6):
            tag_checks.columnconfigure(c, weight=1)
        self.tag_checks_frame = tag_checks
        self.tag_checks = {}
        self._rebuild_tag_checks(4)
        self.tag_checks_frame.bind("<Configure>", self._on_tag_checks_configure)
        self.root.bind("<Configure>", self._on_tag_checks_configure)
        # 编辑按钮：放到勾选群 的右边
        tag_actions = ttk.Frame(tlab)
        tag_actions.grid(row=0, column=5, sticky="e", padx=(6, 0))
        self.btn_edit_tags = ttk.Button(tag_actions, text="编辑", command=self.edit_tags, width=5)
        self.btn_edit_tags.grid(row=0, column=0, sticky="e")
        tlab.rowconfigure(2, minsize=4)
        self._update_tlab_title()
        self._update_tag_edit_text()

        # ---------------- 左侧：发布区域（日历 + 时段 | 发布控制）
        sbox = ttk.LabelFrame(left, text=" 发布 ")

        # 行：日历（放左）+ 时段（中） | 发布控制（右：平台/账号/显示浏览器）
        self.sched = ttk.Frame(sbox)
        self.sched.pack(fill="x", pady=(8, 2))
        self.cal_wrap = ttk.Frame(self.sched)
        self.cal_wrap.pack(side="left")
        self._build_calendar(self.cal_wrap)
        self.slot_wrap = ttk.Frame(self.sched)
        self.slot_wrap.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self._build_slots(self.slot_wrap)
        self.ctrl_wrap = ttk.Frame(self.sched)
        self.ctrl_wrap.pack(side="left", fill="y", padx=(14, 0))

        # 账号选择（上）：一个下拉 + 新增/删除；不同账号对应各自的一套登录/发布
        acct_box = ttk.LabelFrame(self.ctrl_wrap, text=" 账号选择 ")
        acct_box.pack(fill="x", padx=10, pady=(8, 2))
        acct_row = ttk.Frame(acct_box)
        acct_row.pack(fill="x", padx=6, pady=(2, 6))
        self.cmb_account = ttk.Combobox(acct_row, textvariable=self.var_account,
                                        values=list(self.accounts), state="readonly", width=12)
        self.cmb_account.pack(side="left")
        self.cmb_account.bind("<<ComboboxSelected>>", lambda e: self._on_account_change())
        ttk.Button(acct_row, text="新增", command=self._add_account, width=5).pack(side="left", padx=(6, 0))
        ttk.Button(acct_row, text="删除", command=self._del_account, width=5).pack(side="left", padx=(4, 0))

        # 平台账号（下）：四个平台勾选 + 登录（登录/发布都作用于上面选中的账号）
        prow = ttk.LabelFrame(self.ctrl_wrap, text=" 平台账号 ")
        prow.pack(fill="x", padx=10, pady=(2, 2))
        for key, label in PLATFORMS:
            r = ttk.Frame(prow)
            r.pack(fill="x", padx=6, pady=(2, 2))
            ttk.Checkbutton(r, text=label, variable=self.var_platform[key]).pack(side="left")
            ttk.Button(r, text="登录", command=lambda k=key: self._run_login(k), width=10).pack(side="left", padx=(8, 0))

        trow = ttk.Frame(self.ctrl_wrap)
        trow.pack(fill="x", padx=10, pady=(2, 2))
        ttk.Checkbutton(trow, text="显示浏览器", variable=self.var_headed).pack(side="left", padx=(0, 0))
        ttk.Button(trow, text="检查登录", command=lambda: self._run_login_check(), width=10).pack(side="left", padx=(8, 0))

        # 选择状态：放在发布区域最底部，单独一行、占满宽度
        self.lbl_preview = ttk.Label(sbox, text="", font=FONT, foreground=COLOR_BLUE)
        self.lbl_preview.pack(fill="x", padx=12, pady=(2, 8))

        # ---------------- 左侧：操作
        abox = ttk.Frame(left)
        self.btn_run = ttk.Button(abox, text="开始发布", command=self.start, width=12)
        self.btn_stop = ttk.Button(abox, text="停止", command=self.stop, width=7, state="disabled")
        self.prog = ttk.Progressbar(abox, mode="determinate", maximum=100)
        self.prog.pack(side="left", fill="x", expand=True, padx=8)
        self.lbl_prog = ttk.Label(abox, text="就绪", width=12)
        self.lbl_prog.pack(side="left")
        self.btn_run.pack(side="right")
        self.btn_stop.pack(side="right", padx=8)
        abox.pack(side="bottom", fill="x", pady=(6, 6))

        # ---------------- 右侧：平台状态
        stbox = ttk.LabelFrame(right, text=" 发布情况 · 账号 %s " % self.var_account.get())
        self.stbox = stbox
        # 先占住底部固定区域，剩下的空间全部给视频列表，避免小屏幕时按钮被挤出窗口
        abox.pack(side="bottom", fill="x", pady=(6, 6))
        sbox.pack(side="bottom", fill="x", pady=(0, 6))
        tlab.pack(side="bottom", fill="both", expand=False, pady=(0, 0))
        tbox.pack(side="bottom", fill="both", expand=False, pady=(0, 0))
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
        self.log = tk.Text(lbox, height=20, font=FONT_LOG, bg="#141414", fg="#ffffff",
                           insertbackground="#ffffff", borderwidth=0, wrap="word")
        self.log.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        lsb = ttk.Scrollbar(lbox, orient="vertical", command=self.log.yview)
        lsb.pack(side="left", fill="y", padx=(0, 8), pady=8)
        self.log.config(yscrollcommand=lsb.set)
        self.log.tag_config("ok", foreground="#5fd75f")
        self.log.tag_config("err", foreground="#ff6b6b")
        self.log.tag_config("info", foreground="#7cc4ff")
        self.log.tag_config("dim", foreground="#ffffff")

        self.var_mode.trace_add("write", lambda *a: self._refresh_preview())

    # ------------------------------------------------------------ 自动保存
    def _bind_autosave(self):
        for v in self.var_platform.values():
            v.trace_add("write", lambda *a: self._save_config())
        self.var_tags.trace_add("write", lambda *a: (self._sync_tag_checks(), self._update_tbox_title(), self._update_tlab_title(), self._update_tag_edit_text()))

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
        """（重新）生成勾选区；cols 为列数，不传则沿用当前设置。tags.ini 保存后调用，实现“保存→界面更新”。"""
        if cols is None:
            cols = getattr(self, "tag_check_cols", 4)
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
            cb.grid(row=row, column=col, sticky="w", padx=(0, 10), pady=0)
        self.tag_check_cols = cols
        self._sync_tag_checks()

    def _is_window_zoomed(self):
        try:
            return str(self.root.state()) == "zoomed"
        except Exception:
            return False

    def _on_tag_checks_configure(self, event=None):
        """窗口最大化时标签勾选区改为 6 列（恢复窗口后回到 4 列）。"""
        cols = 6 if self._is_window_zoomed() else 4
        if cols != getattr(self, "tag_check_cols", 4):
            self._rebuild_tag_checks(cols)

    def _update_tbox_title(self):
        if not getattr(self, "tbox", None):
            return
        self.tbox.config(text=" 文案 ")

    def _update_tlab_title(self):
        if not getattr(self, "tlab", None):
            return
        chosen = len(self._selected_tags())
        self.tlab.config(
            text=" 标签选择（已选标签 %d 个，来自 tags.ini；点「编辑」维护 tags.ini） " % chosen
        )

    def _update_tag_edit_text(self):
        """把已选标签同步到可换行的只读文本框（Text 不支持 readonly，用 normal->disabled 写入）。"""
        box = getattr(self, "tag_edit", None)
        if box is None:
            return
        txt = ",".join(self._selected_tags())
        try:
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", txt)
            box.configure(state="disabled")
        except tk.TclError:
            pass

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

    # ------------------------------------------------------------ 日历 / 时段
    CELL_W = 40
    CELL_H = 42

    def _build_calendar(self, parent):
        box = ttk.LabelFrame(parent, text=" 日期 ")
        box.pack(side="left", fill="y")

        head = ttk.Frame(box)
        head.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Button(head, text="‹", width=2, command=lambda: self._shift_month(-1)).pack(side="left")
        self.lbl_month = ttk.Label(head, text="", width=9, anchor="center",
                                   font=("Microsoft YaHei UI", 9, "bold"))
        self.lbl_month.pack(side="left", padx=2)
        ttk.Button(head, text="›", width=2, command=lambda: self._shift_month(1)).pack(side="left")
        ttk.Button(head, text="今天", width=5, command=self._goto_today).pack(side="left", padx=(8, 0))

        self.cal_grid = tk.Frame(box)
        self.cal_grid.pack(padx=4, pady=(0, 4))
        self.cal_cells = {}
        self._render_calendar()

    def _render_calendar(self):
        grid = getattr(self, "cal_grid", None)
        if grid is None:
            return
        self._history = load_history()
        for w in list(grid.winfo_children()):
            w.destroy()
        self.cal_cells = {}
        self.lbl_month.config(text="%d年%d月" % (self.cal_month.year, self.cal_month.month))

        for c, name in enumerate(("一", "二", "三", "四", "五", "六", "日")):
            tk.Label(grid, text=name, font=("Microsoft YaHei UI", 8), fg=COLOR_GRAY).grid(
                row=0, column=c, padx=1, pady=(0, 2))

        today = date.today()
        weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(
            self.cal_month.year, self.cal_month.month)
        for r, week in enumerate(weeks, start=1):
            for c, d in enumerate(week):
                if d.month != self.cal_month.month:
                    tk.Label(grid, text="", width=4).grid(row=r, column=c, padx=1, pady=1)
                    continue
                self._make_day_cell(grid, r, c, d, today)
        self._render_slots()

    def _make_day_cell(self, grid, r, c, d, today):
        ds = d.strftime("%Y-%m-%d")
        _busy, published = day_summary(self._history, ds)
        is_past = d < today
        is_selected = (d == self.cal_date)

        if is_selected:
            bg, fg, border = "#1a6fb5", "#ffffff", "#1a6fb5"
        elif is_past:
            bg, fg, border = "#f2f2f2", "#b9b9b9", "#e6e6e6"
        elif d == today:
            bg, fg, border = "#e8f1fa", "#1a6fb5", "#1a6fb5"
        else:
            bg, fg, border = "#fbfbfb", "#222222", "#e2e2e2"

        cell = tk.Frame(grid, width=self.CELL_W, height=self.CELL_H, bg=bg,
                        highlightthickness=1, highlightbackground=border)
        cell.grid(row=r, column=c, padx=1, pady=1)
        cell.grid_propagate(False)
        cell.pack_propagate(False)

        num = tk.Label(cell, text=str(d.day), bg=bg, fg=fg,
                       font=("Microsoft YaHei UI", 9, "bold" if (is_selected or d == today) else "normal"))
        # 日期在上、条数在下：分两行垂直排，避免压住日期
        num.pack(side="top", pady=(0, 0))

        # 只统计真正发布成功的条数：仅勾选时段、还没点开始/还没成功的都不显示
        if published:
            badge = tk.Label(cell, text=str(published), fg="#ffffff",
                             bg="#1e8e3e", bd=0,
                             font=("Microsoft YaHei UI", 7, "bold"), padx=2, pady=0)
            badge.pack(side="top", pady=(0, 0))
            badge.bind("<Button-1>", lambda e, dd=d: self._on_cal_click(dd))

        if not is_past:
            for w in (cell, num):
                w.bind("<Button-1>", lambda e, dd=d: self._on_cal_click(dd))
            try:
                cell.configure(cursor="hand2")
                num.configure(cursor="hand2")
            except Exception:
                pass
        self.cal_cells[ds] = cell

    def _on_cal_click(self, d):
        """点某一天：选中它（今天及以后），并自动切到定时发布。"""
        if d < date.today():
            return
        self.cal_date = d
        if self.var_mode.get() != "schedule":
            self.var_mode.set("schedule")
        self.root.after_idle(self._after_schedule_change)

    def _shift_month(self, delta):
        first = month_first(self.cal_month.year, self.cal_month.month, delta)
        if first < date.today().replace(day=1):
            return
        self.cal_month = first
        if (self.cal_date.year, self.cal_date.month) != (first.year, first.month):
            today = date.today()
            self.cal_date = today if (today.year, today.month) == (first.year, first.month) else first
        self._render_calendar()

    def _goto_today(self):
        today = date.today()
        self.cal_month = today.replace(day=1)
        self.cal_date = today
        self._render_calendar()
        self._refresh_preview()
        self._save_config()

    def _build_slots(self, parent):
        box = ttk.LabelFrame(parent, text=" 时段 ")
        box.pack(side="left", fill="both", expand=True, padx=(8, 0))
        self.slot_box = box
        head_row = ttk.Frame(box)
        head_row.pack(fill="x", padx=8, pady=(6, 0))
        self.slot_head = ttk.Label(head_row, text="", font=FONT, foreground=COLOR_BLUE)
        self.slot_head.pack(side="left")
        # 「立即发布」只在选中今天时出现；勾上后下面时段全部变灰
        self.chk_now = ttk.Checkbutton(head_row, text="立即发布", variable=self.var_now,
                                       command=self._on_now_toggle)
        self.slot_frame = ttk.Frame(box)
        self.slot_frame.pack(fill="both", expand=True, padx=8, pady=(3, 0))
        ttk.Label(box, text="灰色 = 该时段已发布/已排/已过，不能再选", font=("Microsoft YaHei UI", 8),
                  foreground=COLOR_GRAY).pack(anchor="w", padx=8, pady=(2, 6))
        ttk.Label(box, text="点日期就发：今天=立即/明天=定时；时段只能勾一个", font=("Microsoft YaHei UI", 9),
                  foreground=COLOR_GRAY).pack(anchor="w", padx=8, pady=(0, 6))
        self._render_slots()

    def _is_now(self):
        """是否「今天 + 勾了立即发布」：这种情况不排时段，直接发。"""
        return self.cal_date == date.today() and bool(self.var_now.get())

    def _on_now_toggle(self):
        """勾/取消「立即发布」：勾上就清掉今天的时段，下面全部变灰。"""
        ds = self.cal_date.strftime("%Y-%m-%d")
        if self.var_now.get():
            self.slot_sel.pop(ds, None)
        self._render_slots()
        self._refresh_preview()
        self._save_config()

    def _render_slots(self):
        frame = getattr(self, "slot_frame", None)
        if frame is None:
            return
        for w in list(frame.winfo_children()):
            w.destroy()
        self.slot_vars = {}
        self.slot_widgets = {}

        d = getattr(self, "cal_date", date.today())
        ds = d.strftime("%Y-%m-%d")
        is_today = d == date.today()
        busy, _ = day_summary(self._history, ds)
        chosen = set(self.slot_sel.get(ds) or ())
        now = datetime.now()

        # 非今天没有「立即发布」，顺手把勾去掉
        chk = getattr(self, "chk_now", None)
        if chk is not None:
            if is_today:
                if not chk.winfo_manager():
                    chk.pack(side="left", padx=(12, 0))
            else:
                if self.var_now.get():
                    self.var_now.set(False)
                chk.pack_forget()

        now_mode = self._is_now()
        self.slot_head.config(
            text="%02d-%02d%s 可勾选时段" % (d.month, d.day, "（今天）" if is_today else ""))

        for i, (name, hhmm) in enumerate(SLOTS):
            when = slot_dt(d, hhmm)
            used = hhmm in busy
            passed = when <= now
            if now_mode:
                text, state, enabled = "%s %s" % (name, hhmm), "disabled", False
            elif used:
                text, state, enabled = "%s %s（已发）" % (name, hhmm), "disabled", False
            elif passed:
                text, state, enabled = "%s %s（已过）" % (name, hhmm), "disabled", False
            else:
                text, state, enabled = "%s %s" % (name, hhmm), "normal", True
            var = tk.BooleanVar(value=enabled and name in chosen)
            cb = ttk.Checkbutton(frame, text=text, variable=var, state=state)
            if enabled:
                cb.configure(command=lambda n=name, v=var: self._on_slot_toggle(n, v))
            cb.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 14), pady=1)
            self.slot_vars[name] = var
            self.slot_widgets[name] = cb

    def _on_slot_toggle(self, name, var):
        """时段只能勾一个：勾上新的就把同一天其它时段取消。"""
        d = getattr(self, "cal_date", date.today())
        ds = d.strftime("%Y-%m-%d")
        if var.get():
            if self.var_now.get():
                self.var_now.set(False)
            for other, ov in self.slot_vars.items():
                if other != name and ov.get():
                    ov.set(False)
            self.slot_sel[ds] = {name}
        else:
            cur = set(self.slot_sel.get(ds) or ())
            cur.discard(name)
            if cur:
                self.slot_sel[ds] = cur
            else:
                self.slot_sel.pop(ds, None)
        self.root.after_idle(self._after_schedule_change)

    def _after_schedule_change(self):
        self._render_calendar()
        self._refresh_preview()
        self._save_config()

    def selected_times(self):
        """把日历上勾选的 (日期, 时段) 展开成具体时间点，按时间排序。"""
        table = dict(SLOTS)
        out = []
        for ds, names in self.slot_sel.items():
            try:
                d = datetime.strptime(ds, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue
            for name in names:
                hhmm = table.get(name)
                if not hhmm:
                    continue
                out.append(slot_dt(d, hhmm))
        return sorted(out)

    # ------------------------------------------------------------ 预览
    def checked_platforms(self):
        return [k for k, _ in PLATFORMS if self.var_platform[k].get()]

    def _refresh_preview(self):
        sched_on = self.var_mode.get() == "schedule"

        # 定时面板按需显示，立即发布时把高度还给视频列表
        sched = getattr(self, "sched", None)
        if sched is not None:
            if sched_on and not self._sched_visible:
                sched.pack(fill="x", padx=10, pady=(2, 2))
                self._sched_visible = True
            elif not sched_on and self._sched_visible:
                sched.pack_forget()
                self._sched_visible = False

        times = [] if (not sched_on or self._is_now()) else self.selected_times()
        if self._is_now():
            txt = "立即发布（今天）：不排时段，点开始就发"
        elif not sched_on:
            txt = "将立即发布"
        elif not times:
            txt = "定时发布：还没选日期和时段（点左边日历的日期，再勾右边时段）"
        else:
            shown = "、".join(t.strftime("%m-%d %H:%M") for t in times[:6])
            if len(times) > 6:
                shown += " …"
            txt = "定时 %d 个时段：%s" % (len(times), shown)

        parts = [txt]
        videos = self.selected_videos()
        if videos:
            parts.append("视频 %d 个" % len(videos))
            if sched_on and times and len(videos) > len(times):
                parts.append("视频多于时段，多出的顺延到次日同一时段")
        plats = self.checked_platforms()
        if plats:
            names = dict(PLATFORMS)
            parts.append("平台 " + "/".join(names[p] for p in plats))
        self.lbl_preview.config(text="    |    ".join(parts))

    # ------------------------------------------------------------ 账号
    def _refresh_account_values(self):
        if getattr(self, "cmb_account", None) is not None:
            self.cmb_account.config(values=list(self.accounts))
        if self.var_account.get() not in self.accounts:
            self.var_account.set(self.accounts[0] if self.accounts else "main")

    def _on_account_change(self):
        """切账号：下面四个平台的登录/发布就换成这个账号（cookie 文件按账号分开）。"""
        acct = self.var_account.get().strip() or "main"
        self.var_account.set(acct)
        for lb in self.status_labels.values():
            lb.config(text="待发布", foreground=COLOR_GRAY)
        if getattr(self, "stbox", None) is not None:
            self.stbox.config(text=" 发布情况 · 账号 %s " % acct)
        self.log_line("切换到账号：%s（登录 / 检查登录 / 发布都用这个账号）" % acct, "info")
        self._save_config()

    def _add_account(self):
        name = simpledialog.askstring("新增账号", "账号名（用于 sau --account，建议英文/数字）：",
                                      parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name:
            return
        if not ACCOUNT_RE.match(name):
            messagebox.showwarning("新增账号", "账号名只能包含字母、数字、下划线、短横线、点")
            return
        if name not in self.accounts:
            self.accounts.append(name)
            self.accounts.sort(key=lambda a: (a != "main", a.lower()))
            self._refresh_account_values()
            self.log_line("新增账号：%s（点各平台的「登录」扫码后即可用）" % name, "ok")
        self.var_account.set(name)
        self._on_account_change()

    def _del_account(self):
        name = self.var_account.get().strip() or "main"
        if len(self.accounts) <= 1:
            messagebox.showinfo("删除账号", "至少保留一个账号")
            return
        if not messagebox.askyesno("删除账号",
                                   "从列表移除账号「%s」？\n\n只移除账号条目，不删除 cookies/ 下已保存的登录文件。" % name):
            return
        self.accounts = [a for a in self.accounts if a != name]
        self._refresh_account_values()
        self.var_account.set(self.accounts[0])
        self._on_account_change()
        self.log_line("已移除账号：%s" % name, "dim")

    def _run_login_check(self, platform: str | None = None):
        """检查登录：跑 `sau <platform> check --account main`，把输出回显到运行日志，并按 valid/invalid 刷新发布情况。"""
        plats: list[str] = []
        if platform:
            plats = [platform] if platform in self.var_platform else []
        else:
            plats = [k for k, v in self.var_platform.items() if v.get()]
        if not plats:
            messagebox.showinfo("检查登录", "先勾选要检查的平台")
            return
        account = self.var_account.get().strip() or "main"

        def _go():
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            for p in plats:
                self.ui_queue.put(("log", "=== %s ===" % p, "info"))
                try:
                    res = subprocess.run(
                        [SAU, p, "check", "--account", account],
                        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace", env=env,
                        creationflags=0x08000000 if os.name == "nt" else 0, timeout=300,
                    )
                except subprocess.TimeoutExpired:
                    self._set_status(p, "检查超时", COLOR_RED)
                    self.log_line("检查 %s 超时（300 秒）" % p, "err")
                    continue
                except Exception as exc:
                    self._set_status(p, "检查异常", COLOR_RED)
                    self.log_line("检查 %s 异常：%s" % (p, exc), "err")
                    continue

                out = strip_ansi(res.stdout or "").strip()
                for ln in [x for x in out.splitlines() if x.strip()]:
                    low = ln.strip().lower()
                    tag = "ok" if low == "valid" else ("err" if low == "invalid" else None)
                    self.ui_queue.put(("log", ln, tag))
                verdict = self._check_verdict(out)
                if verdict == "valid":
                    self._set_status(p, "登录有效", COLOR_GREEN)
                elif verdict == "invalid":
                    self._set_status(p, "登录失效，需重新登录", COLOR_RED)
                else:
                    self._set_status(p, "状态未知（退出码 %s）" % res.returncode, COLOR_GRAY)
                    self.log_line("未识别到 valid/invalid（退出码 %s）" % res.returncode, "dim")

        threading.Thread(target=_go, daemon=True).start()

    @staticmethod
    def _check_verdict(out: str) -> str:
        """把 check 命令的输出判定为 valid / invalid / 空。

        优先看最后一行（脚本最后会打印 valid 或 invalid）；
        否则按关键字：`cookie 有效` → valid，`cookie 已失效` → invalid。
        """
        if not out:
            return ""
        lines = [ln.strip().lower() for ln in out.splitlines() if ln.strip()]
        if lines:
            last = lines[-1]
            if last == "invalid" or last.endswith(": invalid") or last.endswith(" invalid"):
                return "invalid"
            if last == "valid" or last.endswith(": valid") or last.endswith(" valid"):
                return "valid"
        low = out.lower()
        if "invalid" in low or "已失效" in out or "失效" in out:
            return "invalid"
        if "valid" in low or "有效" in out:
            return "valid"
        return ""

    def _run_login(self, platform: str):
        """执行 `sau <platform> login --account <xxx> --headed`：扫码登录必须打开浏览器，与「显示浏览器」勾选无关。"""
        if not os.path.exists(SAU):
            messagebox.showerror("环境缺失", "没有找到 %s" % SAU)
            return
        cmd = [SAU, platform, "login", "--account", self.var_account.get().strip() or "main", "--headed"]
        self.log_line("$ " + " ".join(cmd), "dim")

        def _go():
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            try:
                code = subprocess.call(
                    cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", env=env,
                    creationflags=0x08000000 if os.name == "nt" else 0, timeout=1800,
                )
                self.ui_queue.put(("log", "登录 %s 完成（退出码 %s）" % (platform, code), "dim"))
            except Exception as exc:
                self.ui_queue.put(("log", "登录 %s 异常：%s" % (platform, exc), "err"))

        threading.Thread(target=_go, daemon=True).start()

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
                elif kind == "hist":
                    self._history = load_history()
                    self._render_calendar()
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

        if self.var_mode.get() == "schedule" and not self._is_now():
            now = datetime.now()
            table = dict(SLOTS)
            picked = []
            for ds, names in sorted(self.slot_sel.items()):
                try:
                    d = datetime.strptime(str(ds), "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    continue
                for name in sorted(names):
                    hhmm = table.get(name)
                    if not hhmm:
                        continue
                    picked.append((slot_dt(d, hhmm), hhmm))
            if not picked:
                messagebox.showwarning("提示", "请先在日历上选择发布日期，再勾选发布时段")
                return
            times, skipped = [], []
            booking_keys = {}
            for when, hhmm in sorted(picked):
                booking_keys[when] = hhmm
                busy, _ = day_summary(self._history, when.strftime("%Y-%m-%d"))
                if when <= now:
                    skipped.append("%s %s 已过" % (when.strftime("%m-%d"), hhmm))
                elif hhmm in busy:
                    skipped.append("%s %s 已发" % (when.strftime("%m-%d"), hhmm))
                else:
                    times.append(when)
            if not times:
                messagebox.showwarning("提示", "选中的时段都已过或已发布过，请重新选择")
                return
            if skipped:
                self.log_line("跳过时段：%s" % "、".join(skipped), "dim")
        else:
            times = []

        jobs = []
        today_str = date.today().strftime("%Y-%m-%d")
        now_hhmm = datetime.now().strftime("%H:%M")
        for video, when in assign_times(videos, times):
            for p in plats:
                jobs.append({
                    "platform": p,
                    "video": video,
                    "schedule": when.strftime("%Y-%m-%d %H:%M") if when else None,
                    "date": when.strftime("%Y-%m-%d") if when else today_str,
                    "slot": booking_keys.get(when, when.strftime("%H:%M")) if when else now_hhmm,
                    "hist": None,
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

        # 任务先落库（pending）：成功后改成 ok 才计入日历数字；定时任务同时占住该时段防止重复排期
        for j in jobs:
            if j["date"] and j["slot"]:
                j["hist"] = history_add(j["date"], j["slot"], j["video"], j["platform"], "pending")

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
                for rest in jobs[i - 1:]:
                    history_update(rest.get("hist"), "fail")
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
            status = "fail"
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
                    status = "ok"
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

            history_update(job.get("hist"), status)
            # 每个平台任务结束后刷新一次日历：成功才会计数
            self.ui_queue.put(("hist",))

        self._set_prog(len(jobs) if not self.stop_flag else 0, "完成")
        self.log_line("全部结束：成功 %d，失败 %d" % (ok, fail), "info")
        if self.log_file:
            self.log_line("完整日志：%s" % self.log_file, "dim")
        self.running = False
        self.ui_queue.put(("hist",))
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
        data = {
            "platforms": {k: v.get() for k, v in self.var_platform.items()},
            "account": self.var_account.get(),
            "accounts": list(self.accounts),
            "dir": self.var_dir.get(),
            "title": self.var_title.get(),
            "desc": self.var_desc.get(),
            "tags": self.var_tags.get(),
            "mode": self.var_mode.get(),
            "now": self.var_now.get(),
            "schedule": {ds: sorted(names) for ds, names in self.slot_sel.items() if names},
            "cal_month": self.cal_month.strftime("%Y-%m"),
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
        accts = d.get("accounts")
        if isinstance(accts, list):
            self.accounts = [str(a).strip() for a in accts if str(a).strip()]
        else:
            # 旧配置没有账号列表：从 cookies/ 里已有的文件推断
            self.accounts = discover_accounts()
        if "main" not in self.accounts:
            self.accounts.insert(0, "main")
        self.accounts.sort(key=lambda a: (a != "main", a.lower()))
        if d.get("account") in self.accounts:
            self.var_account.set(d["account"])
        else:
            self.var_account.set(self.accounts[0])
        self._refresh_account_values()
        if getattr(self, "stbox", None) is not None:
            self.stbox.config(text=" 发布情况 · 账号 %s " % self.var_account.get())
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
        if d.get("now"):
            self.var_now.set(True)

        # 定时选择：{日期: [时段名]}，过期的日期直接丢掉
        today = date.today()
        table = dict(SLOTS)
        sch = d.get("schedule")
        if isinstance(sch, dict):
            for ds in list(sch):
                try:
                    dd = datetime.strptime(str(ds), "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    continue
                if dd < today:
                    continue
                keep = {n for n in (sch.get(ds) or []) if n in table}
                if keep:
                    self.slot_sel[ds] = keep

        # 旧配置兼容：delay 天 + 单个 slot
        if not self.slot_sel and d.get("mode") == "schedule" and d.get("slot") in table:
            try:
                delay = int(d.get("delay") or 1)
            except Exception:
                delay = 1
            dd = today + timedelta(days=max(0, delay))
            self.slot_sel[dd.strftime("%Y-%m-%d")] = {d["slot"]}

        cm = d.get("cal_month")
        if isinstance(cm, str):
            try:
                y, m = [int(x) for x in cm.split("-")]
                first = date(y, m, 1)
                if first >= today.replace(day=1):
                    self.cal_month = first
                    if (self.cal_date.year, self.cal_date.month) != (y, m):
                        self.cal_date = today if (today.year, today.month) == (y, m) else first
            except (ValueError, TypeError):
                pass
        self._render_calendar()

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
