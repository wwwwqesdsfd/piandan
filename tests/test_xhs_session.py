import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from apps.desktop import browser_capture, xhs_session


class XhsSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.library = self.root / "library"
        self.library.mkdir()
        self.released = []
        self.session = xhs_session.XhsSession(self.library, self.after_login)
        self.addCleanup(self.session.close)

    def after_login(self):
        # The recording worker must be able to start immediately in this callback.
        with xhs_session.profile_lease(self.library):
            self.released.append(self.session.ready_id())

    def test_exclusive_persistent_profile_separate_from_video_files(self):
        with xhs_session.profile_lease(self.library) as profile:
            self.assertEqual(profile, self.library / ".xhs-edge" / "profile")
            with self.assertRaises(xhs_session.XhsProfileBusy):
                with xhs_session.profile_lease(self.library):
                    self.fail("concurrent profile lease")
            (profile / "fixture").touch()
        with xhs_session.profile_lease(self.library) as same_profile:
            self.assertTrue((same_profile / "fixture").exists())

    def test_confirmation_wakes_worker_once_and_fresh_instance_reads_generation(self):
        entered = threading.Event()
        done = threading.Event()

        @contextmanager
        def browser(*args, **kwargs):
            self.assertTrue(kwargs["interactive"])
            self.assertTrue(kwargs["edge_only"])
            self.assertEqual(args[2], xhs_session.DOMAINS)
            self.assertEqual(kwargs["user_profile"], self.library / ".xhs-edge" / "profile")
            yield None

        def confirm(_browser):
            entered.set()
            self.assertTrue(done.wait(5))

        with (mock.patch.object(browser_capture, "_browser", side_effect=browser) as launch,
              mock.patch.object(self.session, "_confirm_in_browser", side_effect=confirm)):
            self.session.open_login()
            self.assertTrue(entered.wait(5))
            self.session.open_login()
            done.set()
            self.session.thread.join(6)
        launch.assert_called_once()
        self.assertEqual(self.session.status()["state"], "ready")
        confirmed = self.session.ready_id()
        self.assertRegex(confirmed, r"^[0-9a-f]{32}$")
        self.assertEqual(self.released, [confirmed])
        restored = xhs_session.XhsSession(self.library, self.after_login)
        self.assertEqual(restored.ready_id(), confirmed)
        self.assertEqual(restored.status()["state"], "ready")
        restored.require_login(expected_id="")
        self.assertEqual(restored.ready_id(), confirmed)
        restored.require_login(expected_id=confirmed)
        self.assertIsNone(restored.ready_id())
        self.assertEqual(restored.status()["state"], "idle")

    def test_edge_session_never_imports_previous_browser_confirmation(self):
        old = self.library / ".xhs-browser"
        (old / "profile").mkdir(parents=True)
        (old / "ready").write_text("f" * 32, encoding="ascii")
        (old / "profile" / "fixture").write_text("old-profile", encoding="ascii")
        fresh = xhs_session.XhsSession(self.library, self.after_login)
        self.assertIsNone(fresh.ready_id())
        self.assertEqual(fresh.status()["state"], "idle")
        with xhs_session.profile_lease(self.library) as profile:
            self.assertFalse((profile / "fixture").exists())
        fresh.require_login()
        self.assertEqual((old / "ready").read_text(encoding="ascii"), "f" * 32)

    def test_missing_edge_does_not_substitute_chrome(self):
        chrome = self.root / "Google/Chrome/Application/chrome.exe"
        chrome.parent.mkdir(parents=True)
        chrome.touch()
        env = {name: str(self.root) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")}
        with (mock.patch.dict(browser_capture.os.environ, env),
              mock.patch.object(browser_capture.shutil, "which", return_value=None)):
            self.assertEqual(browser_capture.browser_path(), str(chrome))
            self.assertIsNone(browser_capture.browser_path(edge_only=True))
            self.session.open_login()
            self.session.thread.join(6)
            self.assertEqual(self.session.status()["message"], xhs_session.EDGE_MISSING)

    def test_unverified_close_never_marks_ready(self):
        with (mock.patch.object(browser_capture, "_browser"),
              mock.patch.object(self.session, "_confirm_in_browser", side_effect=RuntimeError("tab closed"))):
            self.session.open_login()
            self.session.thread.join(6)
        self.assertEqual(self.session.status()["state"], "error")
        self.assertIsNone(self.session.ready_id())
        self.assertEqual(self.released, [])

    def test_capture_selects_persistent_profile_only_for_xhs(self):
        directory = self.root / "work"
        with (mock.patch.object(browser_capture, "_browser") as launch,
              mock.patch.object(browser_capture, "_record") as record):
            for url in ("https://xhslink.cn/o/example", "https://www.douyin.com/video/12345"):
                browser_capture.capture(url, directory, lambda: False, xhs_root=self.library)
            self.assertEqual(record.call_count, 2)
            xhs, other = launch.call_args_list
            self.assertEqual(xhs.args[2], xhs_session.DOMAINS)
            self.assertEqual(xhs.kwargs["user_profile"], self.library / ".xhs-edge" / "profile")
            self.assertTrue(xhs.kwargs["edge_only"])
            self.assertNotIn("user_profile", other.kwargs)
            self.assertFalse(other.kwargs.get("edge_only"))

    def player(self, url, gate="", values=()):
        cdp = mock.Mock()
        cdp.cancelled = lambda: False
        replies = {"Page.navigate": {}, "Page.getFrameTree": {"frameTree": {"frame": {"id": "1", "url": url}}},
                   "Page.createIsolatedWorld": {"executionContextId": 1}}
        cdp.call.side_effect = lambda method, *a, **kw: replies[method]
        replies_to_player = iter(values)
        cdp.evaluate.side_effect = lambda code, ctx: gate if code == xhs_session.PAGE_GATE else next(replies_to_player)
        return cdp

    def test_official_rendered_gates_classified_before_recording(self):
        url = "https://www.xiaohongshu.com/explore/1234567890abcdef"
        for gate, exc in (("login", xhs_session.XhsLoginRequired), ("network-risk", xhs_session.XhsAccessRestricted)):
            with self.subTest(gate=gate), self.assertRaises(exc):
                browser_capture._record(self.player(url, gate), url, self.root, "xhs")

    def test_visible_xhs_cdn_source_matches_work_duration_without_account_headers(self):
        url = "https://www.xiaohongshu.com/explore/1234567890abcdef"
        media = "https://sns-video.xhscdn.com/file.mp4"
        cdp = self.player(url, values=[{"source": media, "duration": 22}])
        with mock.patch.object(browser_capture.public_video, "save_mp4") as save:
            self.assertIs(browser_capture._record(cdp, url, self.root, "xhs"), save.return_value)
        save.assert_called_once_with(media, ("xhscdn.com",), self.root / "player-original.mp4", cdp.cancelled,
                                     referer="https://www.xiaohongshu.com/", duration=22)
        self.assertIn('__pvlXhsWorkId="1234567890abcdef"', cdp.evaluate.call_args.args[0])
        other = "https://www.xiaohongshu.com/explore/3333333333333333"
        with (mock.patch.object(browser_capture.public_video, "save_mp4") as save,
              self.assertRaises(browser_capture.PlayerUnavailable)):
            browser_capture._record(self.player(other), url, self.root, "xhs")
        save.assert_not_called()

    def test_published_note_video_leaves_transient_http_failure_for_the_queue(self):
        url = "https://www.xiaohongshu.com/explore/1234567890abcdef"
        media = "https://sns-video.xhscdn.com/published.mp4"
        cdp = self.player(url, values=[{"source": media, "duration": 718, "published": True}])
        failure = HTTPError(media, 503, "Unavailable", {}, None)
        with mock.patch.object(browser_capture.public_video, "save_mp4", side_effect=failure) as save:
            with self.assertRaises(HTTPError) as raised:
                browser_capture._record(cdp, url, self.root, "xhs")
        self.assertEqual(raised.exception.code, 503)
        save.assert_called_once()

    def test_visible_xhs_cdn_refusal_and_blob_fall_back_to_recording(self):
        url = "https://www.xiaohongshu.com/explore/1234567890abcdef"
        for source, tries in (("https://sns-video.xhscdn.com/test.mp4", 1), ("blob:fixture", 0),
                              ("https://xhscdn.com.invalid/test.mp4", 0)):
            cdp = self.player(url, values=[{"source": source, "duration": 22}, {"ready": True, "duration": 22}])
            error = HTTPError(source, 403, "test", {}, None)
            with (self.subTest(source=source), mock.patch.object(browser_capture.time, "sleep"),
                  mock.patch.object(browser_capture.public_video, "save_mp4", side_effect=error) as save,
                  mock.patch.object(browser_capture, "_write_recording") as record):
                self.assertIs(browser_capture._record(cdp, url, self.root, "xhs"), record.return_value)
                self.assertEqual(save.call_count, tries)
                self.assertIn("__pvlInspectSource=false", cdp.evaluate.call_args.args[0])

    def test_restricted_login_page_does_not_wait_or_mark_ready(self):
        cdp = mock.Mock()
        cdp.call.side_effect = [{}, {"frameTree": {"frame": {"id": "1", "url": "https://www.xiaohongshu.com/website-login/error"}}},
                                {"executionContextId": 1}]
        cdp.evaluate.return_value = True
        with self.assertRaises(xhs_session.XhsAccessRestricted):
            self.session._confirm_in_browser(cdp)
        self.assertEqual(self.released, [])

    @unittest.skipUnless(browser_capture.available(edge_only=True), "需要本机 Edge 与 websockets")
    def test_real_edge_keeps_its_own_profile_and_recognizes_only_visible_login_ui(self):
        # A local fixture exercises the same process, profile, DOM checks and shutdown
        # across two launches. Never connect to the platform or inspect any credentials.
        page = self.root / "fixture.html"
        page.write_text('<meta charset="utf-8"><article><a href="file:///user/profile/1234567890abcdef">我</a>'
                        '</article><nav><button>登录</button></nav>', encoding="utf-8")
        with (xhs_session.profile_lease(self.library) as profile,
              mock.patch.object(browser_capture.subprocess, "Popen", wraps=browser_capture.subprocess.Popen) as launches):
            for first in (True, False):
                with browser_capture._browser(self.root, lambda: False, xhs_session.DOMAINS,
                                               user_profile=profile, edge_only=True) as browser:
                    browser.call("Page.navigate", {"url": page.as_uri()})
                    frame = browser.call("Page.getFrameTree")["frameTree"]["frame"]
                    context = browser_capture._frame_id(browser, frame)
                    self.assertFalse(browser.evaluate(xhs_session._SIGNED_IN, context))
                    self.assertFalse(browser.evaluate(xhs_session.LOGIN_PROMPT, context))
                    if first:
                        browser.evaluate("localStorage.setItem('profile-fixture','yes')", context)
                        browser.evaluate("document.querySelector('nav').append(document.querySelector('a'));"
                                         "document.body.insertAdjacentHTML('beforeend','<div role=dialog>验证码登录</div>')",
                                         context)
                        self.assertTrue(browser.evaluate(xhs_session._SIGNED_IN, context))
                        self.assertTrue(browser.evaluate(xhs_session.LOGIN_PROMPT, context))
                        browser.evaluate("document.title='安全限制';document.body.innerText='当前网络存在风险，"
                                         "请切换可靠网络后重试'", context)
                        self.assertEqual(browser.evaluate(xhs_session.PAGE_GATE, context), "network-risk")
                    else:
                        self.assertEqual(browser.evaluate("localStorage.getItem('profile-fixture')", context), "yes")
            self.assertEqual(launches.call_count, 2)
            for launch in launches.call_args_list:
                self.assertIn(Path(launch.args[0][0]).name.lower(), ("msedge.exe", "microsoft-edge"))
                self.assertIn("--headless", launch.args[0])

