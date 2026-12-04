import io
import os
import struct
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from apps.desktop import library, media, nas_sync, phone_library
from apps.desktop.recording import RecordingService
from apps.desktop.recording_queue import RecordingQueue


def movie(payload):
    return struct.pack(">I4sI4s", 8, b"moov", len(payload) + 8, b"mdat") + payload


class NasSyncTests(unittest.TestCase):
    def setUp(self):
        stage = tempfile.TemporaryDirectory(prefix="nas-delivery-")
        self.addCleanup(stage.cleanup)
        env = mock.patch.dict(os.environ, {key: stage.name for key in ("TEMP", "TMP", "TMPDIR")})
        env.start()
        self.addCleanup(env.stop)
        self.work = Path(stage.name)
        self.root = self.work / "library"
        phone_library.recover(self.root)
        self.destination = self.work / nas_sync.FOLDER
        self.destination.mkdir()
        self.sync = nas_sync.NasSync(self.root)

    def item(self, title):
        previous = library.cursor(self.root)
        return self.add_item(previous, title)

    def add_item(self, previous, title):
        library.save_page(self.root, previous, [
            {"seq": previous+1, "submission_id": str(uuid.uuid4()), "raw_share_text": title,
             "received_at": int(time.time())}])
        return library.list_items(self.root)[-1]["item_id"]

    def upload(self, item, payload):
        return media.save_upload(self.root, item, "video.mp4", "full", len(payload), io.BytesIO(payload))

    def declare_destination(self, *, include_existing=False):
        return self.sync.configure(str(self.destination), include_existing)

    def allow_retry(self):
        with library.connection(self.root) as db:
            db.execute("UPDATE nas_deliveries SET retry_at=0")

    def test_all_three_publishers_export_only_future_active_media_once(self):
        old = self.item("既有视频")
        self.upload(old, movie(b"old"))
        self.assertEqual(self.declare_destination()["pending"], 0)
        desktop = self.item("电脑导入")
        self.upload(desktop, movie(b"desktop"))
        phone = movie(b"phone")
        phone_library.import_file(self.root, str(uuid.uuid4()), "手机导入.mp4", len(phone), io.BytesIO(phone))
        auto = self.item("自动保存 https://www.bilibili.com/video/BV1TESTCASEA")
        queue = RecordingQueue(self.root)
        job = queue.claim()
        self.assertEqual(job["item_id"], auto)
        capture = self.work / "capture.mp4"
        capture.write_bytes(movie(b"auto"))
        self.assertIsNotNone(queue.publish(job, capture))
        removed = self.item("不应导出")
        self.upload(removed, movie(b"deleted"))
        library.delete_item(self.root, removed)
        self.assertEqual(self.declare_destination()["pending"], 3)
        before = {row["item_id"]: row for row in library.list_items(self.root)}
        self.assertNotIn("nas_number", before[desktop]["media"][0])
        self.assertTrue(self.sync.run_one())
        self.assertTrue(self.sync.run_one())
        self.assertTrue(self.sync.run_one())
        self.assertFalse(self.sync.run_one())
        files = list(self.destination.iterdir())
        self.assertEqual({f.read_bytes() for f in files},
                         {movie(b"desktop"), movie(b"phone"), movie(b"auto")})
        after = {row["item_id"]: row for row in library.list_items(self.root)}
        self.assertNotIn("nas_number", after[old]["media"][0])
        numbers = {row["media"][0]["nas_number"] for item_id, row in after.items() if item_id != old}
        self.assertEqual({path.name.split(" - ", 1)[0] for path in files}, numbers)
        self.assertEqual(self.sync.status()["delivered"], 3)
        files[0].unlink()
        self.assertFalse(nas_sync.NasSync(self.root).run_one())
        self.assertEqual(len(list(self.destination.iterdir())), 2)
        self.assertEqual(len(library.list_items(self.root)), 4)

    def test_unavailable_directory_retries_after_restart(self):
        item = self.item("旧视频也补投")
        payload = movie(b"retry")
        self.upload(item, payload)
        self.declare_destination(include_existing=True)
        before = self.work / "hidden-share"
        self.destination.rename(before)
        self.assertTrue(self.sync.run_one())
        self.assertRegex(self.sync.status()["last_error"], "暂时不可用")
        self.assertFalse(self.sync.run_one())
        before.rename(self.destination)
        self.allow_retry()
        restarted = nas_sync.NasSync(self.root)
        self.assertTrue(restarted.run_one())
        self.assertEqual([f.read_bytes() for f in self.destination.iterdir()], [payload])
        self.assertFalse(restarted.status()["last_error"])

    def test_copies_deleted_during_transfer_are_not_published(self):
        self.declare_destination()
        item = self.item("删除竞态")
        self.upload(item, movie(b"delete while preparing"))
        copy = self.sync._copy

        def delete_after_staging(*args):
            copy(*args)
            library.delete_item(self.root, item)

        with mock.patch.object(self.sync, "_copy", side_effect=delete_after_staging):
            self.assertTrue(self.sync.run_one())
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertEqual(list((self.root / "pending").glob("nas-*.part")), [])
        self.assertEqual(self.sync.status()["pending"], 0)

    def test_changed_source_is_detected_and_incomplete_file_stays_private(self):
        self.declare_destination()
        item = self.item("校验变化")
        data = movie(b"abc")
        self.upload(item, data)
        info = library.list_items(self.root)[0]["media"][0]
        original = library.media_path(self.root, info["relative_path"])
        original.write_bytes(movie(b"def"))
        self.assertTrue(self.sync.run_one())
        self.assertRegex(self.sync.status()["last_error"], "校验记录")
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertEqual(list((self.root / "pending").glob("nas-*.part")), [])
        original.write_bytes(data)
        self.allow_retry()
        self.sync.run_one()
        self.assertEqual([f.read_bytes() for f in self.destination.iterdir()], [data])

    def test_restart_after_rename_verifies_existing_file_without_recreating_removed_copy(self):
        self.declare_destination()
        self.upload(self.item("恢复投递"), movie(b"rename crash"))
        self.upload(self.item("已删除副本"), movie(b"removed after rename"))
        publish = nas_sync.publish_without_overwrite

        def publish_then_fail(stage, destination):
            publish(stage, destination)
            raise OSError("mocked process ended before writing receipt")

        with mock.patch.object(nas_sync, "publish_without_overwrite", side_effect=publish_then_fail):
            self.assertTrue(self.sync.run_one())
            self.assertTrue(self.sync.run_one())
        next(f for f in self.destination.iterdir() if f.read_bytes() == movie(b"removed after rename")).unlink()
        self.allow_retry()
        restarted = nas_sync.NasSync(self.root)
        self.assertTrue(restarted.run_one())
        self.assertTrue(restarted.run_one())
        self.assertFalse(restarted.run_one())
        self.assertEqual(restarted.status()["delivered"], 1)
        self.assertEqual(restarted.status()["pending"], 1)
        self.assertRegex(restarted.status()["last_error"], "待核对")
        self.assertEqual([f.read_bytes() for f in self.destination.iterdir()], [movie(b"rename crash")])

    def test_only_dedicated_folder_is_allowed(self):
        with self.assertRaises(ValueError):
            self.sync.configure(str(self.root / "media"))
        self.destination.rmdir()
        with self.assertRaises(ValueError):
            self.declare_destination()
        self.assertFalse(self.sync.status()["enabled"])

    def test_background_save_starts_client_before_direct_download(self):
        events = mock.Mock()
        events.client.ensure_running.return_value = "started"
        self.sync = nas_sync.NasSync(self.root, launcher=events.client)
        self.declare_destination()
        item = self.item("https://www.bilibili.com/video/BV1TESTCASEA")
        payload = movie(b"direct download")

        def download(job, url, directory, cancelled):
            result = directory / "direct.mp4"
            result.write_bytes(payload)
            return result

        events.download.side_effect = download
        worker = RecordingService(self.root, archive=events.download, engine=events.capture, ready=lambda: True,
                                  before_save=self.sync.prepare_recording)
        with mock.patch.object(tempfile, "tempdir", str(self.work)):
            self.assertTrue(worker.run_one())
        self.assertEqual([call[0] for call in events.mock_calls], ["client.ensure_running", "download"])
        self.assertEqual(worker.queue.statuses()[item]["state"], "done")

    def test_background_capture_waits_for_failed_client_launch_and_then_retries(self):
        events = mock.Mock()
        events.client.ensure_running.side_effect = [OSError("绿联暂时启动失败"), "running"]
        events.download.return_value = None
        self.sync = nas_sync.NasSync(self.root, launcher=events.client)
        self.declare_destination()
        item = self.item("https://www.bilibili.com/video/BV1TESTCASEA")
        payload = movie(b"recording")

        def capture(url, directory, cancelled):
            result = directory / "recording.mp4"
            result.write_bytes(payload)
            return result

        events.capture.side_effect = capture
        worker = RecordingService(self.root, archive=events.download, engine=events.capture, ready=lambda: True,
                                  before_save=self.sync.prepare_recording)
        with mock.patch.object(tempfile, "tempdir", str(self.work)):
            self.assertTrue(worker.run_one())
            waiting = worker.queue.statuses()[item]
            self.assertEqual(waiting["state"], "retry")
            self.assertIn("绿联", waiting["message"])
            self.assertEqual(self.sync.status()["client_launch"]["state"], "error")
            self.assertEqual(library.list_items(self.root)[0]["media"], [])
            self.assertFalse(worker.run_one())
            self.assertEqual([call[0] for call in events.mock_calls], ["client.ensure_running"])

            retry_time = max(waiting["next_retry_at"], int(time.time()) + 61)
            with mock.patch("apps.desktop.recording_queue.time.time", return_value=retry_time):
                self.assertTrue(worker.run_one())

        self.assertEqual([call[0] for call in events.mock_calls],
                         ["client.ensure_running", "client.ensure_running", "download", "capture"])
        self.assertEqual(worker.queue.statuses()[item]["state"], "done")

    def test_preparing_capture_skips_client_if_nas_is_not_configured(self):
        client = mock.Mock()
        self.sync = nas_sync.NasSync(self.root, launcher=client)
        self.sync.prepare_recording()
        client.ensure_running.assert_not_called()

    def test_launch_only_after_commit_and_resume_after_restart(self):
        client = mock.Mock()
        client.ensure_running.return_value = "started"
        self.sync = nas_sync.NasSync(self.root, launcher=client)
        self.declare_destination()
        item = self.item("等待视频落盘")
        self.assertFalse(self.sync.run_one())
        client.ensure_running.assert_not_called()
        self.upload(item, movie(b"launch after delivery"))
        self.assertTrue(self.sync.run_one())
        self.assertEqual(self.sync.status()["client_launch"]["state"], "pending")
        client.ensure_running.assert_not_called()

        restarted = nas_sync.NasSync(self.root, launcher=client)
        self.assertTrue(restarted.run_one())
        self.assertFalse(restarted.run_one())
        client.ensure_running.assert_called_once_with()
        self.assertEqual(restarted.status()["client_launch"]["state"], "started")
        self.assertEqual(restarted.status()["delivered"], 1)

    def test_failed_launch_retries_without_reexporting_video(self):
        client = mock.Mock()
        client.ensure_running.side_effect = [OSError("绿联暂时启动失败"), "running"]
        self.sync = nas_sync.NasSync(self.root, launcher=client)
        self.declare_destination()
        self.upload(self.item("保留待同步文件"), movie(b"retry launch"))
        self.assertTrue(self.sync.run_one())
        self.assertTrue(self.sync.run_one())
        self.assertFalse(self.sync.run_one())
        self.assertEqual(self.sync.status()["client_launch"]["state"], "error")
        self.assertEqual(len(list(self.destination.iterdir())), 1)
        with library.connection(self.root) as db:
            db.execute("UPDATE nas_client_start SET retry_at=0")
        self.assertTrue(self.sync.run_one())
        self.assertEqual(self.sync.status()["client_launch"]["state"], "running")
        self.assertEqual(len(list(self.destination.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
