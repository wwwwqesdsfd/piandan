import io
import os
import struct
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from apps.desktop import library, media, media_deletion, nas_autopublish, nas_playback, nas_storage, nas_sync, phone_library
from apps.desktop.recording_queue import RecordingQueue


def movie(payload):
    return struct.pack(">I4sI4s", 8, b"moov", len(payload) + 8, b"mdat") + payload


class NasPrimaryPublishTests(unittest.TestCase):
    def setUp(self):
        stage = tempfile.TemporaryDirectory(prefix="nas-primary-publish-")
        self.addCleanup(stage.cleanup)
        env = mock.patch.dict(os.environ, {key: stage.name for key in ("TEMP", "TMP", "TMPDIR")})
        env.start()
        self.addCleanup(env.stop)
        self.home = Path(stage.name)
        self.root = self.home / "library"
        phone_library.recover(self.root)
        self.destination = self.home / library.NAS_FOLDER
        self.destination.mkdir()
        self.sync = nas_sync.NasSync(self.root)
        self.sync.configure(str(self.destination))
        with library.connection(self.root) as db:
            nas_storage.enable(db, self.root)
        self.phone_key = str(uuid.uuid4())

    def item(self, text):
        previous = library.cursor(self.root)
        library.save_page(self.root, previous, [{"seq": previous + 1, "submission_id": str(uuid.uuid4()),
                                                "raw_share_text": text, "received_at": int(time.time())}])
        return library.list_items(self.root)[-1]["item_id"]

    def upload(self, item, payload):
        return media.save_upload(self.root, item, "video.mp4", "full", len(payload), io.BytesIO(payload))

    def test_number_follows_file_when_reservations_finish_out_of_order(self):
        item = self.item("同一作品")
        payload = movie(b"desktop")
        with mock.patch.object(media, "publish", side_effect=OSError("interrupted before publish")):
            with self.assertRaises(OSError):
                self.upload(item, payload)
        phone_id = self.phone_upload(movie(b"phone"))["media_id"]
        media.recover(self.root)
        desktop_id = self.upload(item, payload)
        self.assertLess(phone_id, desktop_id)
        picture = movie(b"clip")
        clip_id = media.save_upload(self.root, item, "clip.mp4", "clip", len(picture), io.BytesIO(picture))
        expected = {desktop_id: "PD-000001", phone_id: "PD-000002", clip_id: "PD-000003"}
        for entry in (f for row in library.list_items(self.root) for f in row["media"]):
            serial = expected[entry["media_id"]]
            self.assertEqual(entry["nas_number"], serial)
            self.assertTrue(Path(entry["relative_path"]).name.startswith(serial + " - "))
        paired = nas_playback.public_items(self.root, phone_library.list_items(self.root))
        self.assertEqual({f["media_id"]: f["nas_number"] for row in paired for f in row["nas_files"]}, expected)
        self.assertTrue(all(not row["media"] for row in paired))  # No NAS playback shares are bound.
        library.delete_item(self.root, item)
        next_item = self.item("新作品")
        self.upload(next_item, movie(b"next"))
        latest = next(row for row in library.list_items(self.root) if row["item_id"] == next_item)
        self.assertEqual(latest["media"][0]["nas_number"], "PD-000004")

    def test_existing_file_gets_a_number_on_inbox_start_without_renaming(self):
        item = self.item("旧文件")
        media_id = self.upload(item, movie(b"old"))
        old_name = "历史视频.mp4"
        relative = library.NAS_PREFIX + old_name
        with library.connection(self.root) as db:
            original = db.execute("SELECT relative_path FROM media_files WHERE media_id=?", (media_id,)).fetchone()[0]
            library.media_path(self.root, original).rename(self.destination / old_name)
            db.execute("UPDATE media_files SET relative_path=? WHERE media_id=?", (relative, media_id))
            db.execute("UPDATE nas_deliveries SET filename=? WHERE media_id=?", (old_name, media_id))
            db.execute("UPDATE nas_media_paths SET relative_path=? WHERE relative_path=?", (relative, original))
            db.execute("DROP TABLE nas_video_numbers")
        self.assertNotIn("nas_number", library.list_items(self.root)[0]["media"][0])
        for _ in range(2):
            phone_library.recover(self.root)
            current = library.list_items(self.root)[0]["media"][0]
            self.assertEqual((current["relative_path"], current["nas_number"]), (relative, "PD-000001"))
            self.assertTrue((self.destination / old_name).is_file())

    def phone_upload(self, payload):
        return phone_library.import_file(self.root, self.phone_key, "手机导入.mp4", len(payload), io.BytesIO(payload))

    def check_storage(self, expected):
        stored = {entry["media_id"]: entry for item in library.list_items(self.root) for entry in item["media"]}
        paths = {key: library.media_path(self.root, entry["relative_path"]) for key, entry in stored.items()}
        self.assertEqual({key: file.read_bytes() for key, file in paths.items()}, expected)
        self.assertEqual(set(self.destination.iterdir()), set(paths.values()))
        self.assertEqual(list((self.root / "media").iterdir()), [])
        self.assertEqual(list((self.root / "pending").iterdir()), [])
        self.assertEqual(self.sync.status()["delivered"], len(expected))
        self.assertFalse(self.sync.run_one())
        return paths

    def test_desktop_phone_and_background_save_publish_only_in_sync_folder(self):
        desktop, phone, recorded = (movie(value) for value in (b"desktop", b"phone", b"recorded"))
        desk_id = self.upload(self.item("电脑导入"), desktop)
        phone_id = self.phone_upload(phone)["media_id"]
        item = self.item("后台保存 https://www.bilibili.com/video/BV1TESTCASEA")
        queue = RecordingQueue(self.root)
        job = queue.claim()
        self.assertEqual(job["item_id"], item)
        capture = self.home / "capture.mp4"
        try:
            capture.write_bytes(recorded)
            capture_id = queue.publish(job, capture)
        finally:
            capture.unlink(missing_ok=True)
        self.assertEqual(queue.statuses()[item]["state"], "done")
        self.assertEqual({item["media"][0]["media_id"] for item in phone_library.list_items(self.root)},
                         {desk_id, phone_id, capture_id})
        self.check_storage({desk_id: desktop, phone_id: phone, capture_id: recorded})

    def test_published_file_recovers_after_database_transaction_fails(self):
        desktop, phone = movie(b"desktop"), movie(b"phone")
        item = self.item("电脑导入")
        with mock.patch.object(nas_storage, "record_delivery", side_effect=OSError("interrupted after rename")):
            with self.assertRaises(OSError):
                self.upload(item, desktop)
            with self.assertRaises(OSError):
                self.phone_upload(phone)
        self.assertEqual([it["media"] for it in library.list_items(self.root)], [[]])
        self.assertEqual({file.read_bytes() for file in self.destination.iterdir()}, {desktop, phone})
        media.recover(self.root)
        phone_library.recover(self.root)
        self.check_storage({self.upload(item, desktop): desktop, self.phone_upload(phone)["media_id"]: phone})

    def test_phone_keeps_staged_upload_while_sync_folder_is_unavailable(self):
        payload = movie(b"phone")
        unavailable = self.home / "temporarily-unavailable"
        self.destination.rename(unavailable)
        try:
            with self.assertRaises(OSError):
                self.phone_upload(payload)
            phone_library.recover(self.root)
            self.assertEqual([file.read_bytes() for file in (self.root / "pending").iterdir()], [payload])
            self.assertEqual(phone_library.list_items(self.root), [])
        finally:
            unavailable.rename(self.destination)
        phone_library.recover(self.root)
        self.check_storage({self.phone_upload(payload)["media_id"]: payload})

    def test_reimport_repairs_missing_file_but_does_not_replace_changed_file(self):
        payload = movie(b"original")
        item = self.item("电脑导入")
        saved = self.upload(item, payload)
        target = self.check_storage({saved: payload})[saved]
        target.unlink()
        self.assertEqual(self.upload(item, payload), saved)
        self.check_storage({saved: payload})
        different = movie(b"replaced")
        target.write_bytes(different)
        with self.assertRaises(ValueError):
            self.upload(item, payload)
        self.assertEqual(target.read_bytes(), different)

    def test_future_folder_covers_all_save_paths_excludes_old_and_recovers_after_restart(self):
        old = self.item("稍后才下载的旧收藏")
        folder = self.destination / library.NAS_MOBILE_FOLDER
        folder.mkdir()
        self.assertEqual(nas_autopublish.prepare(self.root), old)
        future = self.item("新收藏")
        self.assertEqual(nas_autopublish.prepare(self.root), old)
        old_id = self.upload(old, movie(b"old"))
        clip = movie(b"partial")
        clip_id = media.save_upload(self.root, future, "segment.mp4", "clip", len(clip), io.BytesIO(clip))
        new_id = self.upload(future, movie(b"new"))
        phone_id = self.phone_upload(movie(b"phone"))["media_id"]
        auto = self.item("https://www.bilibili.com/video/BV1TESTCASEA")
        worker = RecordingQueue(self.root)
        job = worker.claim()
        self.assertEqual(job["item_id"], auto)
        capture = self.home / "recording.mp4"
        capture.write_bytes(movie(b"capture"))
        captured_id = worker.publish(job, capture)
        with library.connection(self.root) as db:
            paths = {r[0]: library.media_path(self.root, r[1]) for r in db.execute(
                "SELECT media_id,relative_path FROM media_files")}
        self.assertEqual({mid for mid, path in paths.items() if path.parent == folder},
                         {new_id, phone_id, captured_id})
        self.assertEqual({mid for mid, path in paths.items() if path.parent == self.destination}, {old_id, clip_id})
        self.assertEqual(set(folder.iterdir()), {paths[new_id], paths[phone_id], paths[captured_id]})
        self.assertFalse(list((self.root / "media").iterdir()))
        with mock.patch.object(nas_playback, "folder_configured", return_value=True, create=True), \
                mock.patch.object(nas_playback, "folder_error", return_value="", create=True) as error, \
                mock.patch.object(nas_playback, "bind_folder_file", create=True,
                                  side_effect=[nas_playback.ShareUnavailable("still uploading"), None, None, None]) as bind:
            error.return_value = "目录分享已过期，请更新。"
            self.assertFalse(self.sync.run_one())
            self.assertTrue(self.sync.status()["auto_publish"]["needs_renewal"])
            bind.assert_not_called()
            error.return_value = ""
            self.assertTrue(self.sync.run_one())  # First share waits for NAS upload.
            self.assertTrue(self.sync.run_one())  # Another file can become ready meanwhile.
            self.assertTrue(self.sync.run_one())
            self.assertFalse(self.sync.run_one())
            status = self.sync.status()["auto_publish"]
            self.assertEqual((status["pending"], status["ready"]), (1, 2))
            self.assertTrue(status["last_error"])
            with library.connection(self.root) as db:
                db.execute("UPDATE nas_mobile_publish_jobs SET retry_at=0")
            restarted = nas_sync.NasSync(self.root)
            self.assertTrue(restarted.run_one())
            self.assertFalse(restarted.run_one())
            self.assertEqual([call.args[1] for call in bind.call_args_list], [new_id, phone_id, captured_id, new_id])
            self.assertEqual({call.args[2] for call in bind.call_args_list}, {p.name for p in folder.iterdir()})
            self.assertEqual(restarted.status()["auto_publish"]["ready"], 3)
            media_deletion.MediaDeletion(self.root).delete_item(future)
            self.assertFalse(paths[new_id].exists())
            self.assertTrue(paths[phone_id].is_file())
            self.assertEqual(restarted.status()["auto_publish"]["ready"], 2)

    def test_folder_must_be_empty_and_managed_paths_stay_within_it(self):
        folder = self.destination / library.NAS_MOBILE_FOLDER
        folder.mkdir()
        (folder / "existing.mp4").write_bytes(movie(b"private"))
        with self.assertRaisesRegex(ValueError, "空"):
            nas_autopublish.prepare(self.root)
        self.assertFalse(self.sync.status()["auto_publish"]["prepared"])
        for name in ("../existing.mp4", "/existing.mp4", "folder/existing.mp4", "folder\\existing.mp4"):
            with self.assertRaises(ValueError):
                library.media_path(self.root, nas_autopublish.PREFIX + name)


if __name__ == "__main__":
    unittest.main()
