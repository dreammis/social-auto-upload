# -*- coding: utf-8 -*-
"""抖音上传器 Cookie 校验回归测试。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from uploader.douyin_uploader import main as douyin_main


class DouyinCookieAuthTests(unittest.TestCase):
    """验证创作者后台页面状态不会被误报。"""

    def check_page(self, error_text=""):
        """使用指定页面错误文案执行 Cookie 校验。"""
        page = SimpleNamespace(
            url="https://creator.douyin.com/creator-micro/content/upload",
            goto=AsyncMock(),
            wait_for_timeout=AsyncMock(),
        )

        def text_locator(text):
            count = int(bool(error_text) and text == "页面暂时无法打开")
            return SimpleNamespace(count=AsyncMock(return_value=count))

        page.get_by_text = text_locator
        context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        browser = SimpleNamespace(
            new_context=AsyncMock(return_value=context),
            close=AsyncMock(),
        )
        playwright = SimpleNamespace(
            chromium=SimpleNamespace(launch=AsyncMock(return_value=browser))
        )
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=playwright)
        manager.__aexit__ = AsyncMock(return_value=None)
        with tempfile.TemporaryDirectory() as directory:
            account_file = Path(directory) / "cookie.json"
            account_file.write_text("{}", encoding="utf-8")
            with (
                patch.object(douyin_main, "async_playwright", return_value=manager),
                patch.object(
                    douyin_main,
                    "set_init_script",
                    new=AsyncMock(side_effect=lambda value: value),
                ),
            ):
                return asyncio.run(douyin_main.cookie_auth(account_file))

    def test_creator_error_page_is_not_valid(self):
        """页面暂时无法打开时不得返回有效。"""
        self.assertFalse(self.check_page("页面暂时无法打开"))

    def test_creator_upload_page_is_valid(self):
        """正常上传页继续返回有效。"""
        self.assertTrue(self.check_page())


if __name__ == "__main__":
    unittest.main()
