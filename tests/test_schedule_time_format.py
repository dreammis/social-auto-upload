import asyncio
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

import uploader.tencent_uploader.main as tencent_main
import uploader.xiaohongshu_uploader.main as xhs_main


class WindowsLegacyDatetime(datetime):
    """模拟 Windows + Python<=3.12 + 非中文代码页：strftime 格式串里只要有非 ASCII 字符就抛错。"""

    def strftime(self, fmt):
        if not fmt.isascii():
            raise UnicodeEncodeError("locale", fmt, 0, 1, "encoding error")
        return super().strftime(fmt)


class RecordingLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def filter(self, **kwargs):
        return self

    def locator(self, selector):
        return RecordingLocator(self.page, f"{self.selector} >> {selector}")

    def nth(self, index):
        return self

    async def click(self, **kwargs):
        self.page.actions.append(("click", self.selector))

    async def fill(self, value):
        self.page.actions.append(("fill", self.selector, value))


class RecordingKeyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, key):
        self.page.actions.append(("press", key))

    async def type(self, text, delay=None):
        self.page.actions.append(("type", text))


class DayCell:
    def __init__(self, page, day):
        self.page = page
        self.day = day

    async def evaluate(self, script):
        return "weui-desktop-picker__table-cell"

    async def inner_text(self):
        return str(self.day)

    async def click(self):
        self.page.actions.append(("click-day", self.day))


class RecordingPage:
    def __init__(self, month_label=""):
        self.actions = []
        self.month_label = month_label
        self.keyboard = RecordingKeyboard(self)

    def locator(self, selector):
        return RecordingLocator(self, selector)

    async def click(self, selector):
        self.actions.append(("click", selector))

    async def inner_text(self, selector):
        return self.month_label

    async def query_selector_all(self, selector):
        return [DayCell(self, day) for day in range(1, 29)]

    async def wait_for_timeout(self, timeout):
        return None


class ScheduleTimeFormatTests(unittest.TestCase):
    def test_simulated_legacy_strftime_rejects_non_ascii_format(self):
        value = WindowsLegacyDatetime(2026, 3, 9, 8, 5)
        with self.assertRaises(UnicodeEncodeError):
            value.strftime("%Y年%m月%d日 %H:%M")
        with self.assertRaises(UnicodeEncodeError):
            f"{value:%Y年}"

    def test_xiaohongshu_schedule_does_not_pass_chinese_to_strftime(self):
        app = xhs_main.XiaoHongShuVideo(
            title="demo",
            file_path="demo.mp4",
            tags=[],
            publish_date=0,
            account_file="account.json",
        )
        page = RecordingPage()
        publish_date = WindowsLegacyDatetime(2026, 3, 9, 8, 5)

        with patch.object(xhs_main.asyncio, "sleep", new=AsyncMock()):
            with patch.object(xhs_main.xiaohongshu_logger, "info") as mock_info:
                asyncio.run(app.set_schedule_time_xiaohongshu(page, publish_date))

        self.assertIn("2026年03月09日 08:05", mock_info.call_args.args[0])
        self.assertIn(
            ("fill", ".d-datepicker-input-filter input.d-text", "2026-03-09 08:05"),
            page.actions,
        )

    def test_tencent_schedule_month_label_keeps_zero_padded_format(self):
        app = tencent_main.TencentBaseUploader(publish_date=0, account_file="account.json")
        page = RecordingPage(month_label="03月")
        publish_date = WindowsLegacyDatetime(2026, 3, 9, 8, 5)

        asyncio.run(app.set_schedule_time_tencent(page, publish_date))

        self.assertNotIn(("click", "button.weui-desktop-btn__icon__right"), page.actions)
        self.assertIn(("click-day", 9), page.actions)
        self.assertIn(("type", "08"), page.actions)

    def test_tencent_schedule_switches_month_when_label_differs(self):
        app = tencent_main.TencentBaseUploader(publish_date=0, account_file="account.json")
        page = RecordingPage(month_label="02月")
        publish_date = WindowsLegacyDatetime(2026, 3, 9, 8, 5)

        asyncio.run(app.set_schedule_time_tencent(page, publish_date))

        self.assertIn(("click", "button.weui-desktop-btn__icon__right"), page.actions)


if __name__ == "__main__":
    unittest.main()
