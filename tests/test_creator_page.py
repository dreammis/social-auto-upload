"""Offline tests. No account files, browser process or uploads."""
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch


SITES = ("douyin", "ks", "weibo", "hupu", "xiaohongshu", "zhihu")


class CreatorPageTests(IsolatedAsyncioTestCase):
    def configure(self, site, *, login=False):
        suffix = "session" if site == "zhihu" else "main"
        module = import_module(f"uploader.{site}_uploader.{suffix}")
        stack = ExitStack()
        self.addCleanup(stack.close)

        def mock(name, value):
            stack.enter_context(patch.object(module, name, value))

        browser = MagicMock()
        browser.close = AsyncMock()
        page = MagicMock()
        page.url = "https://example.org/content/upload"
        page.goto = AsyncMock(return_value=None)
        page.wait_for_timeout = AsyncMock()
        context = MagicMock()
        context.new_page = AsyncMock(return_value=page)
        browser.new_context = AsyncMock(return_value=context)
        runtime = MagicMock()
        launch = runtime.chromium.launch = AsyncMock(return_value=browser)
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=runtime)
        mock("async_playwright", lambda: manager)
        if hasattr(module, "set_init_script"):
            mock("set_init_script", AsyncMock(return_value=context))
        if hasattr(module, "_resolve_account_file"):
            mock("_resolve_account_file", lambda path: path)

        hint = MagicMock()
        hint.first = hint
        hint.count = AsyncMock(return_value=int(login))
        hint.is_visible = AsyncMock(return_value=login)
        page.get_by_text.return_value = hint
        page.locator.return_value = hint
        hint.wait_for = AsyncMock()
        if site == "hupu":
            mock("_create_stealth_context", AsyncMock(return_value=context))
            mock("_new_stealth_page", AsyncMock(return_value=page))
            page.get_by_role.return_value.count = AsyncMock(return_value=1)
            if login:
                page.url = "https://example.org/login"
        if site == "ks":
            mock("LOCAL_CHROME_PATH", self.chrome)
        if site == "zhihu":
            mock("load_zhihu_identity", lambda path: "author")
            mock("read_zhihu_identity", AsyncMock(return_value="author"))
            if login:
                page.url = "https://example.org/signin"
        check = getattr(module, "check_zhihu_account" if site == "zhihu" else "cookie_auth")
        return check, page, browser, launch

    chrome = None

    async def test_existing_calls_and_opt_in(self):
        for site in SITES:
            with self.subTest(site=site):
                check, page, browser, launch = self.configure(site)
                self.assertTrue(await check(str(Path(__file__))))
                browser.close.assert_awaited_once()
                browser.close.reset_mock()

                async def inspect_page(current):
                    self.assertIs(current, page)
                    browser.close.assert_not_awaited()

                callback = AsyncMock(side_effect=inspect_page)
                self.assertTrue(await check(__file__, on_ready=callback))
                callback.assert_awaited_once_with(page)
                browser.close.assert_awaited_once()

    async def test_failed_operation_is_never_retried_or_reported_as_logout(self):
        for site in SITES:
            with self.subTest(site=site):
                check, page, browser, launch = self.configure(site)
                callback = AsyncMock(side_effect=RuntimeError("operation failed"))
                with self.assertRaisesRegex(RuntimeError, "operation failed"):
                    await check(__file__, on_ready=callback)
                callback.assert_awaited_once_with(page)
                launch.assert_awaited_once()
                browser.close.assert_awaited_once()

    async def test_login_page_does_not_call_editor(self):
        for site in SITES:
            with self.subTest(site=site):
                check, page, browser, launch = self.configure(site, login=True)
                callback = AsyncMock()
                self.assertFalse(await check(__file__, on_ready=callback))
                callback.assert_not_awaited()
                self.assertEqual(browser.close.await_count, launch.await_count)

    async def test_kuaishou_window_is_opt_in(self):
        for self.chrome in (None, "example-chrome"):
            check, _, _, launch = self.configure("ks")
            await check(__file__)
            self.assertTrue(launch.await_args.kwargs["headless"])
            await check(__file__, visible_editor=True)
            self.assertFalse(launch.await_args.kwargs["headless"])
