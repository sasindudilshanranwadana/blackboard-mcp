import asyncio
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from blackboard import auth


class FakePlaywrightContextManager:
    def __init__(self, playwright):
        self.playwright = playwright

    async def __aenter__(self):
        return self.playwright

    async def __aexit__(self, exc_type, exc, traceback):
        return None


class AuthCacheTests(unittest.TestCase):
    def test_cookie_cache_is_private_and_round_trips(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "session.json"
            with patch.object(auth, "CACHE_PATH", cache_path):
                auth.save_cookies({"JSESSIONID": "session", "ignored": "value"})

                self.assertEqual(auth.load_cached_cookies(), {"JSESSIONID": "session"})
                self.assertEqual(stat.S_IMODE(cache_path.stat().st_mode), 0o600)

    def test_insecure_cookie_cache_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "session.json"
            cache_path.write_text(json.dumps({"JSESSIONID": "session"}))
            cache_path.chmod(0o644)

            with patch.object(auth, "CACHE_PATH", cache_path):
                self.assertIsNone(auth.load_cached_cookies())

    def test_cookie_cache_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "target.json"
            target.write_text("{}")
            cache_path = Path(temp_dir) / "session.json"
            cache_path.symlink_to(target)

            with patch.object(auth, "CACHE_PATH", cache_path):
                with self.assertRaises(RuntimeError):
                    auth.save_cookies({"JSESSIONID": "session"})


class PersistentBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_reuses_origin_scoped_profile_and_closes_context(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            profile_root = Path(temp_dir) / "profiles"
            page = AsyncMock()
            page.goto = AsyncMock()
            context = AsyncMock()
            context.pages = [page]
            context.cookies = AsyncMock(
                return_value=[{"name": "JSESSIONID", "value": "session"}]
            )
            chromium = AsyncMock()
            chromium.launch_persistent_context = AsyncMock(return_value=context)
            playwright = type("Playwright", (), {"chromium": chromium})()

            with (
                patch.object(auth, "PROFILE_ROOT", profile_root),
                patch.object(auth, "CACHE_PATH", Path(temp_dir) / "session.json"),
                patch.object(auth, "async_playwright", return_value=FakePlaywrightContextManager(playwright)),
                patch.object(auth, "_wait_for_login", AsyncMock(return_value=True)),
                patch.object(auth.asyncio, "sleep", AsyncMock()),
            ):
                first = await auth.interactive_login("https://learn.example.edu")
                second = await auth.interactive_login("https://learn.example.edu")

            self.assertEqual(first, {"JSESSIONID": "session"})
            self.assertEqual(second, first)
            calls = chromium.launch_persistent_context.await_args_list
            self.assertEqual(calls[0].args[0], calls[1].args[0])
            self.assertTrue(str(calls[0].args[0]).startswith(str(profile_root)))
            self.assertEqual(context.close.await_count, 2)


class AuthManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_refreshes_share_one_login(self):
        manager = auth.AuthManager()
        login_started = asyncio.Event()
        finish_login = asyncio.Event()

        async def fake_login():
            login_started.set()
            await finish_login.wait()
            return {"JSESSIONID": "session"}

        with (
            patch.object(auth.settings, "base_url", "https://learn.example.edu"),
            patch.object(auth, "interactive_login", side_effect=fake_login) as login,
        ):
            first = asyncio.create_task(manager.get_cookies(force_refresh=True))
            await login_started.wait()
            second = asyncio.create_task(manager.get_cookies(force_refresh=True))
            await asyncio.sleep(0)
            finish_login.set()
            results = await asyncio.gather(first, second)

        self.assertEqual(results, [{"JSESSIONID": "session"}] * 2)
        self.assertEqual(login.call_count, 1)


if __name__ == "__main__":
    unittest.main()
