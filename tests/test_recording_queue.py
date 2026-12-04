import io
import struct
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from apps.desktop import browser_capture, library, media, nas_playback, public_social
from apps.desktop.recording import RecordingService
from apps.desktop.recording_queue import NO_PLAYER_ERROR, XHS_LOGIN_WAIT, XHS_PROFILE_BUSY, RecordingQueue


MOVIE = struct.pack(">I4sI4s", 8, b"moov", 8, b"mdat")


class RecordingQueueTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="background-record-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.root = self.work / "library"
        library.initialize(self.root)
        self.queue = RecordingQueue(self.root)
        self.queue.recover()
        self.file = self.work / "capture.mp4"
        self.file.write_bytes(MOVIE)

    def add(self, text):
        previous = library.cursor(self.root)
        library.save_page(self.root, previous, [dict(seq=previous + 1, submission_id=str(uuid.uuid4()),
                          raw_share_text=text, received_at=int(time.time()))])
        return library.list_items(self.root)[-1]["item_id"]

    def test_queue_existing_and_new_items_once_and_skip_ineligible_media(self):
        note = self.add("https://www.xiaohongshu.com/explore/676666666666666666666666")
        library.update_details(self.root, note, {"content_type": "image_text"})
        saved = self.add("已经导入")
        media.save_upload(self.root, saved, "original.mp4", "full", len(MOVIE), io.BytesIO(MOVIE))
        video = self.add("https://www.bilibili.com/video/BV1TESTCASEA?p=3")
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: self.queue.claim(), range(2)))
        self.assertEqual(sum(job is not None for job in claims), 1)
        job = next(job for job in claims if job)
        self.assertEqual((job["item_id"], job["selected_part"]), (video, 3))
        self.assertIsNotNone(self.queue.publish(job, self.file))
        self.assertIsNone(self.queue.publish(job, self.file))
        self.assertIsNone(self.queue.claim())
        statuses = self.queue.statuses()
        self.assertNotIn(note, statuses)
        self.assertEqual(statuses[saved]["state"], "done")
        self.assertEqual(statuses[video]["state"], "done")
        new = self.add("https://b23.tv/example")
        self.assertEqual(self.queue.claim()["item_id"], new)

    def test_recover_unrecognized_xhs_share_and_retry_original_job_only_once(self):
        link = "https://xhslink.cn/o/ExampleCode"
        item = self.add("作品 " + link)
        job = self.queue.claim()
        self.queue.finish(job, "needs_action", "请在收藏详情补充这条作品的完整链接。")
        with library.connection(self.root) as db:
            db.execute("UPDATE items SET platform='unknown',original_url=NULL WHERE item_id=?", (item,))
        library.initialize(self.root)
        retry = self.queue.claim()
        self.assertEqual((retry["item_id"], retry["job_id"], retry["original_url"], retry["platform"]),
                         (item, job["job_id"], link, "xiaohongshu"))
        self.queue.finish(retry, "needs_action", "来源站点要求先登录才能播放")
        library.initialize(self.root)
        self.assertIsNone(self.queue.claim())
        self.assertEqual(len(library.list_items(self.root)), 1)

    def test_verified_nas_full_video_does_not_need_to_be_recorded_again(self):
        item = self.add("已在 NAS 的收藏")
        media_id = media.save_upload(self.root, item, "original.mp4", "full", len(MOVIE), io.BytesIO(MOVIE))
        with library.connection(self.root) as db:
            relative = db.execute("SELECT relative_path FROM media_files WHERE media_id=?", (media_id,)).fetchone()[0]
            db.execute(nas_playback.MEMBERS_SCHEMA)
            db.execute("INSERT INTO nas_playback_folder_files VALUES(?,?)", (media_id, "original.mp4"))
        library.media_path(self.root, relative).unlink()
        self.assertIsNone(self.queue.claim())
        self.assertEqual(self.queue.statuses()[item]["state"], "done")
        with self.assertRaisesRegex(ValueError, "已有完整视频"):
            self.queue.retry(item)

    def test_xhs_upgrade_diagnoses_old_missing_player_once_and_keeps_other_failures(self):
        xhs = self.add("https://xhslink.cn/o/OldNote")
        self.queue.finish(self.queue.claim(), "needs_action", NO_PLAYER_ERROR)
        other = self.add("https://b23.tv/other")
        self.queue.finish(self.queue.claim(), "needs_action", NO_PLAYER_ERROR)
        with library.connection(self.root) as db:
            db.execute("DROP TABLE recording_xhs_login")  # Previous version of this test library.
        upgraded = RecordingQueue(self.root)
        retry = upgraded.claim()
        self.assertEqual((retry["item_id"], retry["attempt_count"]), (xhs, 1))
        upgraded.finish(retry, "needs_action", NO_PLAYER_ERROR)
        restarted = RecordingQueue(self.root)
        restarted.xhs_login_completed("verified-session")
        self.assertIsNone(restarted.claim())
        self.assertEqual(restarted.statuses()[other]["state"], "needs_action")

    def test_xhs_login_wait_survives_restart_and_late_result_cannot_repark_after_login(self):
        item = self.add("https://xhslink.cn/o/One")
        job = self.queue.claim()
        self.assertTrue(self.queue.wait_for_xhs_session(job, XHS_LOGIN_WAIT))
        restarted = RecordingQueue(self.root)
        restarted.recover()
        self.assertIsNone(restarted.claim())
        self.assertEqual(restarted.statuses()[item]["reason"], "xhs_login")
        self.assertEqual(restarted.xhs_waiting_count(), 1)
        another = self.add("https://xhslink.cn/o/Two")
        in_flight = restarted.claim()
        restarted.xhs_login_completed("first-login")
        self.assertFalse(restarted.wait_for_xhs_session(in_flight, XHS_LOGIN_WAIT))
        self.assertEqual(restarted.xhs_waiting_count(), 0)
        for expected in (item, another):
            retry = restarted.claim()
            self.assertEqual((retry["item_id"], retry["xhs_login_id"]), (expected, "first-login"))
            self.assertIsNotNone(restarted.publish(retry, self.file))
        self.assertIsNone(restarted.claim())
        expired = self.add("https://xhslink.cn/o/Three")
        self.assertTrue(restarted.wait_for_xhs_session(restarted.claim(), XHS_LOGIN_WAIT))
        restarted.xhs_login_completed("first-login")  # Startup replay of a consumed login marker.
        self.assertIsNone(restarted.claim())
        busy = self.add("https://xhslink.cn/o/Four")
        restarted.finish(restarted.claim(), "retry", XHS_PROFILE_BUSY)
        restarted.xhs_login_completed("second-login")
        self.assertEqual([restarted.claim()["item_id"], restarted.claim()["item_id"]], [expired, busy])

    def test_public_login_then_missing_player_parks_until_confirmed_login_and_publishes(self):
        item = self.add("https://xhslink.cn/o/PrivateVideo")
        links = mock.Mock(side_effect=public_social.XhsPublicLoginPage("login"))
        engine = mock.Mock(side_effect=[browser_capture.PlayerUnavailable(NO_PLAYER_ERROR), self.file])
        worker = RecordingService(self.root, archive=links, engine=engine, ready=lambda: True)
        marker = mock.Mock(return_value=None)
        with mock.patch.object(worker.xhs_session, "ready_id", marker):
            self.assertTrue(worker.run_one())
            self.assertFalse(worker.run_one())
            self.assertEqual(worker.queue.statuses()[item]["reason"], "xhs_login")
            marker.return_value = "verified"
            worker.xhs_login_completed()
            self.assertTrue(worker.run_one())
            self.assertEqual(worker.queue.statuses()[item]["state"], "done")
            self.assertEqual(len(library.list_items(self.root)[0]["media"]), 1)

    def test_anonymous_redirect_cannot_invalidate_a_previously_verified_session(self):
        item = self.add("https://xhslink.cn/o/Unavailable")
        worker = RecordingService(self.root, engine=mock.Mock(side_effect=browser_capture.PlayerUnavailable(NO_PLAYER_ERROR)),
                                  archive=mock.Mock(side_effect=public_social.XhsPublicLoginPage("login")), ready=lambda: True)
        with (mock.patch.object(worker.xhs_session, "ready_id", return_value="verified"),
              mock.patch.object(worker.xhs_session, "require_login") as invalidate):
            worker.xhs_login_completed()
            self.assertTrue(worker.run_one())
            self.assertEqual(worker.queue.statuses()[item]["state"], "retry")
            invalidate.assert_not_called()

    def test_browser_explicit_login_gate_invalidates_only_the_session_used_by_job(self):
        item = self.add("https://xhslink.cn/o/Expired")
        worker = RecordingService(self.root, engine=mock.Mock(side_effect=browser_capture.XhsLoginRequired()),
                                  archive=lambda *_: None, ready=lambda: True)
        with (mock.patch.object(worker.xhs_session, "ready_id", return_value="expired-id"),
              mock.patch.object(worker.xhs_session, "require_login") as invalidate):
            worker.xhs_login_completed()
            self.assertTrue(worker.run_one())
            self.assertEqual(worker.queue.statuses()[item]["reason"], "xhs_login")
            invalidate.assert_called_once_with(expected_id="expired-id")

    def test_official_risk_message_parks_without_relogin_until_user_reconnects(self):
        item = self.add("https://xhslink.cn/o/Restricted")
        capture = mock.Mock(side_effect=[browser_capture.XhsAccessRestricted(), self.file])
        worker = RecordingService(self.root, engine=capture, archive=lambda *_: None, ready=lambda: True)
        with (mock.patch.object(worker.xhs_session, "ready_id", return_value="first") as marker,
              mock.patch.object(worker.xhs_session, "require_login") as invalidate):
            worker.xhs_login_completed()
            self.assertTrue(worker.run_one())
            status = worker.queue.statuses()[item]
            self.assertEqual((status["state"], status["reason"]), ("needs_action", "xhs_access_restricted"))
            self.assertIn("当前网络存在风险", status["message"])
            self.assertEqual(worker.xhs_waiting_count(), 0)
            self.assertFalse(worker.run_one())
            worker.xhs_login_completed()
            self.assertFalse(worker.run_one())
            marker.return_value = "reconnected"
            worker.xhs_login_completed()
            self.assertTrue(worker.run_one())
            self.assertEqual(worker.queue.statuses()[item]["state"], "done")
            invalidate.assert_not_called()

    def test_persisted_pause_interrupt_recovery_and_backoff(self):
        item = self.add("https://b23.tv/example")
        self.assertTrue(self.queue.enabled())
        first = self.queue.claim()
        self.queue.set_enabled(False)
        self.assertTrue(self.queue.is_current(first))
        restarted = RecordingQueue(self.root)
        restarted.recover()
        self.assertFalse(restarted.is_current(first))
        self.assertFalse(restarted.enabled())
        self.assertIsNone(restarted.claim())
        restarted.set_enabled(True)
        now = 1_800_000_000
        with mock.patch("apps.desktop.recording_queue.time.time", return_value=now) as clock:
            for attempt, delay in enumerate((15, 60, 300, 900, 900), start=1):
                job = restarted.claim()
                self.assertEqual(job["attempt_count"], attempt)
                restarted.finish(job, "retry", "远端连接中断")
                next_retry_at = now + delay
                restarted = RecordingQueue(self.root)
                restarted.recover()
                status = restarted.statuses()[item]
                self.assertEqual((status["state"], status["next_retry_at"]), ("retry", next_retry_at))
                clock.return_value = next_retry_at - 1
                self.assertIsNone(restarted.claim())
                now = clock.return_value = next_retry_at
            retry = restarted.claim()
            self.assertEqual(retry["attempt_count"], 6)
            restarted.finish(retry, "retry", "远端连接中断")
            restarted.retry(item)
            retry = restarted.claim()
            self.assertEqual(retry["attempt_count"], 1)
            restarted.release(retry)
            self.assertEqual(restarted.claim()["attempt_count"], 1)

    def test_service_start_revives_legacy_transient_failures_and_preserves_login_requirement(self):
        expected = {}
        for name, old_state, message, new_state in (
            ("network", "failed", "网络连接中断，稍后自动重试。", "retry"),
            ("storage", "failed", "读取或写入文件失败，请检查网络和本机剩余空间。", "retry"),
            ("browser", "needs_action", "等待后台浏览器响应超时", "retry"),
            ("login", "needs_action", "原作品要求登录后才能播放", "needs_action"),
        ):
            item = self.add("https://b23.tv/" + name)
            self.queue.finish(self.queue.claim(), old_state, message)
            expected[item] = new_state

        self.queue.set_enabled(False)
        worker = RecordingService(self.root)
        self.addCleanup(worker.close)
        worker.start()
        statuses = worker.queue.statuses()
        self.assertEqual({item: status["state"] for item, status in statuses.items()}, expected)
        for item, state in expected.items():
            if state == "retry":
                self.assertIsInstance(statuses[item]["next_retry_at"], int)
            else:
                self.assertIsNone(statuses[item]["next_retry_at"])

    def test_changed_target_manual_import_and_removed_items_do_not_publish(self):
        item = self.add("https://b23.tv/example")
        short = self.queue.claim()
        library.update_details(self.root, item, {"content_type": "video",
                               "source_url": "https://www.bilibili.com/video/BV1TESTCASEA"})
        self.assertFalse(self.queue.is_current(short))
        job = self.queue.claim()
        self.assertEqual(job["source_url"], "https://www.bilibili.com/video/BV1TESTCASEA")
        original_save = media.save_upload

        def import_manual_first(*args, **kwargs):
            original_save(self.root, item, "manual.mp4", "full", len(MOVIE), io.BytesIO(MOVIE))
            return original_save(*args, **kwargs)

        with mock.patch.object(media, "save_upload", side_effect=import_manual_first):
            self.assertIsNone(self.queue.publish(job, self.file))
        self.assertEqual(len(library.list_items(self.root)[0]["media"]), 1)
        self.assertEqual(self.queue.statuses()[item]["state"], "done")
        with self.assertRaises(ValueError):
            self.queue.retry(item)
        target = library.media_path(self.root, library.list_items(self.root)[0]["media"][0]["relative_path"])
        target.unlink()  # Only the copy inside this isolated test fixture.
        self.assertEqual(self.queue.statuses()[item]["state"], "needs_action")
        self.queue.retry(item)
        missing = self.queue.claim()
        library.delete_item(self.root, item)
        self.assertFalse(self.queue.is_current(missing))
        self.assertFalse(self.queue.release(missing))
        self.assertIsNone(self.queue.publish(missing, self.file))
        self.assertIsNone(self.queue.claim())
        self.assertEqual(self.queue.statuses(), {})

    def test_action_required_jobs_do_not_repeat_without_an_explicit_retry(self):
        item = self.add("没有链接的分享")
        job = self.queue.claim()
        self.queue.finish(job, "needs_action", "请补充可播放的作品链接")
        self.assertIsNone(self.queue.claim())
        self.assertEqual(self.queue.statuses()[item]["message"], "请补充可播放的作品链接")
        library.update_details(self.root, item, {"content_type": "video",
                               "source_url": "https://www.douyin.com/video/123456"})
        self.queue.retry(item)
        job = self.queue.claim()
        self.assertEqual(job["source_url"], "https://www.douyin.com/video/123456")
        library.update_details(self.root, item, {"content_type": "image_text"})
        self.assertFalse(self.queue.is_current(job))
        self.assertIsNone(self.queue.claim())
        with self.assertRaises(ValueError):
            self.queue.retry(item)
        library.update_details(self.root, item, {"content_type": "video"})
        self.assertEqual(self.queue.claim()["item_id"], item)
