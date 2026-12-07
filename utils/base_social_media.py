import os
from pathlib import Path
from typing import List

from conf import BASE_DIR

SOCIAL_MEDIA_DOUYIN = "douyin"
SOCIAL_MEDIA_TENCENT = "tencent"
SOCIAL_MEDIA_TIKTOK = "tiktok"
SOCIAL_MEDIA_BILIBILI = "bilibili"
SOCIAL_MEDIA_KUAISHOU = "kuaishou"


def get_supported_social_media() -> List[str]:
    return [SOCIAL_MEDIA_DOUYIN, SOCIAL_MEDIA_TENCENT, SOCIAL_MEDIA_TIKTOK, SOCIAL_MEDIA_KUAISHOU]


def get_cli_action() -> List[str]:
    return ["upload", "login", "watch"]


async def set_init_script(context):
    """按需注入 stealth.min.js 反检测脚本。

    默认**不注入**。patchright 本身已自带反检测能力，通常不需要这个额外脚本；
    而实测证明 stealth.min.js 会破坏多个平台的核心流程：

    - 支付宝：阻止登录 iframe 注入、阻止内容创作平台（qiankun 微应用）渲染
      —— 仓库 alipay_uploader 中已自行注释掉，注释与本函数结论一致。
    - 抖音：注入后发布页 [class^="long-card"] 永不渲染，上传卡死在无进度状态，
      uploader 等不到「重新上传」完成标志并反复命中「上传失败」无限重传。
      本机 A/B 实测（同一 33MB 文件）：注入 40s+ 无任何进度；不注入 8–10s 上传完成。

    需要时设环境变量 SAU_FORCE_STEALTH=1 强制注入（例如遇到确实需要伪装的环境）。
    """
    if (os.environ.get("SAU_FORCE_STEALTH") or "") == "1":
        stealth_js_path = Path(BASE_DIR / "utils/stealth.min.js")
        await context.add_init_script(path=stealth_js_path)
    return context
