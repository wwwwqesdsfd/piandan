"""Offline acceptance of collection, background capture, publication and HTTP playback."""

import base64
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

from apps.desktop import browser_capture, library, local_cover
from apps.desktop.recording import LEGACY_PLAYER_ERROR, RecordingService
from apps.desktop.service import Handler
from apps.inbox.service import Inbox


SAMPLE = Path(__file__).resolve().parents[1] / "apps" / "recorder" / "sample.webm"
BILI_URL = "https://www.bilibili.com/video/BV1TESTCASEA"
BILI_EMBED = "https://player.bilibili.com/player.html?bvid=BV1TESTCASEA&p=1&autoplay=1&muted=0&danmaku=0"


class BackgroundRecordingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="piandan-recording-http-")
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        for patcher in (mock.patch.dict(os.environ, {k: str(path) for k in ("TMP", "TEMP", "TMPDIR")}),
                        mock.patch.object(tempfile, "tempdir", str(path))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.lib = path / "library"
        library.initialize(self.lib)
        self.inbox = Inbox(path / "inbox")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.root = self.lib
        host = "127.0.0.1:{}".format(self.server.server_port)
        self.server.hosts = {host}
        self.url = "http://" + host
        thread = threading.Thread(target=self.server.serve_forever, args=(0.03,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def service(self, *, engine, archive):
        worker = RecordingService(self.lib, engine=engine, archive=archive, ready=lambda: True)
        self.server.recording = worker
        self.addCleanup(worker.close)
        return worker

    def collect(self):
        self.inbox.submit(str(uuid.uuid4()), "测试作品 " + BILI_URL)
        before = library.cursor(self.lib)
        library.save_page(self.lib, before, self.inbox.page(before, 30)["submissions"])

    def api(self, path, body=None):
        req = Request(self.url + path, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", "X-Library-Request": "1"})
        with urlopen(req, timeout=4) as response:
            return json.load(response)

    def check_playback(self, item, expected):
        self.assertEqual(item["recording"]["state"], "done")
        self.assertEqual(len(item["media"]), 1)
        file = item["media"][0]
        self.assertEqual(file["coverage"], "full")
        self.assertTrue(file["available"])
        media_url = self.url + "/api/media/" + str(file["media_id"])
        with urlopen(media_url, timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), "video/webm")
            self.assertEqual(response.read(), expected)
        with urlopen(Request(media_url, headers={"Range": "bytes=0-15"}), timeout=5) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), expected[:16])

    def test_background_worker_publishes_once_and_survives_restart(self):
        calls = []

        def archive(job, url, directory, cancelled):
            self.assertEqual(url, BILI_URL)
            self.assertFalse(cancelled())
            calls.append(job["item_id"])
            return Path(shutil.copyfile(SAMPLE, Path(directory) / "movie.webm"))

        engine = mock.Mock(side_effect=AssertionError("available archive should take precedence"))
        worker = self.service(archive=archive, engine=engine)
        self.api("/api/recording", {"enabled": False})
        worker.start()
        self.collect()
        self.assertFalse(self.api("/api/recording")["enabled"])
        self.api("/api/recording", {"enabled": True})
        until = time.monotonic() + 12
        while time.monotonic() < until:
            item, = self.api("/api/items")["items"]
            if item["recording"]["state"] == "done":
                break
            time.sleep(0.05)
        self.check_playback(item, SAMPLE.read_bytes())
        worker.close()
        restart = self.service(archive=archive, engine=engine)
        restart.run_one()
        self.check_playback(self.api("/api/items")["items"][0], SAMPLE.read_bytes())
        self.assertEqual(calls, [item["item_id"]])
        engine.assert_not_called()

    def test_background_worker_retries_a_write_failure_and_publishes_without_manual_action(self):
        self.collect()

        def source(url, directory, cancelled):
            return Path(shutil.copyfile(SAMPLE, directory / "recovered.webm"))

        worker = self.service(archive=lambda *_: None, engine=source)
        failures = [OSError("模拟磁盘短暂不可写"), mock.DEFAULT]
        with (mock.patch("apps.desktop.recording_queue.RETRY_DELAYS", (1,)),
              mock.patch.object(worker.queue, "publish", wraps=worker.queue.publish, side_effect=failures) as publish):
            worker.start()
            waiting = None
            until = time.monotonic() + 10
            while time.monotonic() < until:
                item, = self.api("/api/items")["items"]
                if item["recording"]["state"] == "retry":
                    waiting = item["recording"]
                elif item["recording"]["state"] == "done":
                    break
                time.sleep(0.05)
            worker.close()
        self.assertIsNotNone(waiting)
        self.assertEqual(waiting["attempts"], 1)
        self.assertIsInstance(waiting["next_retry_at"], int)
        self.assertIsNone(item["recording"]["next_retry_at"])
        self.check_playback(item, SAMPLE.read_bytes())
        self.assertEqual(publish.call_count, 2)

    def test_refused_source_keeps_failure_and_can_retry_one_item(self):
        self.collect()

        def source(url, directory, cancelled):
            return Path(shutil.copyfile(SAMPLE, Path(directory) / "recovered.webm"))

        archive = mock.Mock(return_value=None)
        refusal = mock.Mock(side_effect=RuntimeError("原作品要求登录后才能播放"))
        worker = self.service(archive=archive, engine=refusal)
        worker.run_one()
        failed, = self.api("/api/items")["items"]
        self.assertEqual(failed["recording"]["state"], "needs_action")
        self.assertIn("登录", failed["recording"]["message"])
        self.assertEqual(failed["media"], [])
        worker.close()
        restart = self.service(archive=archive, engine=source)
        item, = restart.items()
        self.assertEqual(item["recording"], failed["recording"])
        self.api("/api/items/{}/record".format(item["item_id"]), {})
        restart.run_one()
        self.check_playback(self.api("/api/items")["items"][0], SAMPLE.read_bytes())
        refusal.assert_called_once()
        self.assertEqual(archive.call_count, 2)

    def test_background_capture_resumes_old_failure_and_tries_the_original_page(self):
        self.collect()
        archive = mock.Mock(return_value=None)
        running = []

        def capture(url, directory, cancelled, *, progress):
            if url == BILI_EMBED:
                raise browser_capture.PlayerUnavailable("站外播放器尚未加载")
            progress(64)
            item, = self.api("/api/items")["items"]
            running.append(item["recording"])
            return Path(shutil.copyfile(SAMPLE, directory / "capture.webm"))

        with mock.patch.object(browser_capture, "capture", side_effect=capture) as engine:
            worker = self.service(archive=archive, engine=engine)
            job = worker.queue.claim()
            self.assertTrue(worker.queue.finish(job, "needs_action", LEGACY_PLAYER_ERROR))
            worker.start()
            until = time.monotonic() + 8
            while time.monotonic() < until:
                item, = self.api("/api/items")["items"]
                if item["recording"]["state"] == "done":
                    break
                time.sleep(0.05)
            worker.close()

        archive.assert_called_once()
        self.assertEqual([call.args[0] for call in engine.call_args_list], [BILI_EMBED, BILI_URL])
        self.assertEqual(running[0]["state"], "running")
        self.assertIn("1 分 4 秒", running[0]["message"])
        self.check_playback(item, SAMPLE.read_bytes())

    def test_unavailable_player_retries_only_three_attempts(self):
        self.collect()
        error = browser_capture.PlayerUnavailable("没有找到可自动播放的播放器")
        with (mock.patch.object(browser_capture, "capture", side_effect=error) as engine,
              mock.patch("apps.desktop.recording_queue.RETRY_DELAYS", (0,))):
            worker = self.service(archive=lambda *_: None, engine=engine)
            for attempt, expected in enumerate(("retry", "retry", "needs_action"), 1):
                self.assertTrue(worker.run_one())
                item, = self.api("/api/items")["items"]
                self.assertEqual(item["recording"]["attempts"], attempt)
                self.assertEqual(item["recording"]["state"], expected)
            self.assertFalse(worker.run_one())

        self.assertEqual([call.args[0] for call in engine.call_args_list], [BILI_EMBED, BILI_URL] * 3)

    def test_protected_player_does_not_trigger_fallback_or_automatic_retry(self):
        self.collect()
        error = RuntimeError("播放器使用了内容保护，无法录制")
        with mock.patch.object(browser_capture, "capture", side_effect=error) as engine:
            worker = self.service(archive=lambda *_: None, engine=engine)
            self.assertTrue(worker.run_one())
            self.assertFalse(worker.run_one())

        engine.assert_called_once()
        self.assertEqual(engine.call_args.args[0], BILI_EMBED)
        item, = self.api("/api/items")["items"]
        self.assertEqual(item["recording"]["state"], "needs_action")
        self.assertIn("内容保护", item["recording"]["message"])

    @unittest.skipUnless(browser_capture.available(), "本机缺少 Chrome/Edge 或浏览器连接组件")
    def test_cover_from_local_video_is_a_decoded_frame(self):
        sample = Path(shutil.copyfile(SAMPLE, self.lib.parent / "离线样片.webm"))
        mime, content = local_cover.thumbnail(sample, lambda: False)
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(content.startswith(b"\xff\xd8\xff"))
        self.assertTrue(content.endswith(b"\xff\xd9"))
        self.assertGreater(len(content), 1800)
        self.assertEqual(sample.read_bytes(), SAMPLE.read_bytes())

    def record_sample(self, directory, cancelled, events=""):
        source = base64.b64encode(SAMPLE.read_bytes()).decode("ascii")
        html = f'<video width="512" height="288" preload="auto" {events} src="data:video/webm;base64,{source}"></video>'
        page = "data:text/html;base64," + base64.b64encode(html.encode()).decode("ascii")
        with browser_capture._browser(directory, cancelled) as browser:
            return browser_capture._record(browser, page, Path(directory), None, fixture=True)

    @unittest.skipUnless(browser_capture.available(), "本机缺少 Chrome/Edge 或浏览器连接组件")
    def test_player_rewinding_on_ended_preserves_a_complete_recording(self):
        saved = self.record_sample(self.lib.parent, lambda: False, 'onended="this.currentTime=0"')
        self.assertIn(b"A_OPUS", saved.read_bytes())

    @unittest.skipUnless(browser_capture.available(), "本机缺少 Chrome/Edge 或浏览器连接组件")
    def test_player_skipping_to_end_cannot_publish_a_complete_recording(self):
        with self.assertRaisesRegex(RuntimeError, "播放未完整结束"):
            self.record_sample(self.lib.parent, lambda: False,
                               'onplaying="if (!this.skipped) {this.skipped=true; setTimeout(()=>this.currentTime=this.duration-0.15,450)}"')

    @unittest.skipUnless(browser_capture.available(), "本机缺少 Chrome/Edge 或浏览器连接组件")
    def test_headless_capture_of_a_fixed_audiovisual_source(self):
        self.collect()

        def record_fixture(url, directory, cancelled):
            self.assertEqual(url, BILI_URL)
            # Substitute only the source page: the normal browser, media recorder,
            # audible/visible checks and file writer all run against the local sample.
            return self.record_sample(directory, cancelled)

        worker = self.service(archive=lambda *_: None, engine=record_fixture)
        worker.run_one()
        item, = self.api("/api/items")["items"]
        self.assertEqual(item["recording"]["state"], "done", item["recording"])
        saved = library.media_path(self.lib, item["media"][0]["relative_path"]).read_bytes()
        self.assertNotEqual(saved, SAMPLE.read_bytes())
        self.assertIn(b"A_OPUS", saved)
        self.assertTrue(b"V_VP8" in saved or b"V_VP9" in saved)
        self.check_playback(item, saved)


if __name__ == "__main__":
    unittest.main()
