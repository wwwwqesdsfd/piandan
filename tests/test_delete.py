"""Removing a collection preserves incoming receipts and removes its registered videos."""

import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import struct
import tempfile
import unittest
import uuid
from unittest import mock
from unittest.mock import Mock

import backup
from apps.desktop import library, media, media_deletion, nas_storage, nas_sync, phone_library
from apps.desktop.sync import Synchronizer
from apps.inbox.service import Inbox


BILI = "https://www.bilibili.com/video/BV1TESTCASEA"
MOVIE = struct.pack(">I4sI4s", 8, b"moov", 8, b"mdat")


class DeleteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="piandan-delete-")
        self.addCleanup(self.temp.cleanup)
        self.run_dir = Path(self.temp.name)
        self.data = self.run_dir / "data"
        self.lib = self.data / "library"
        library.initialize(self.lib)
        self.inbox = Inbox(self.data / "inbox")

    def collect(self, text):
        identifier = str(uuid.uuid4())
        self.inbox.submit(identifier, text)
        self.sync_page()
        return identifier

    def sync_page(self):
        cursor = library.cursor(self.lib)
        records = self.inbox.page(cursor, 50)["submissions"]
        last = library.save_page(self.lib, cursor, records)
        proof = Synchronizer(self.lib, "http://127.0.0.1", self.data / "inbox/sync.token").local_checkpoint(last)
        self.inbox.acknowledge(last, proof)

    def test_retries_and_new_share_after_delete(self):
        first = self.collect(BILI)
        self.collect(BILI)
        self.collect("另一个收藏")
        with library.connection(self.lib) as db:
            db.execute("INSERT INTO jobs(item_id,request_key,kind) VALUES(1,'test/resolve','resolve')")
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: library.delete_item(self.lib, 1), range(3)))
        with self.assertRaises(KeyError):
            library.update_watch(self.lib, 1, {"watch_state": "watched"})
        with self.assertRaises(KeyError):
            library.update_details(self.lib, 1, {"content_type": "video"})
        with self.assertRaises(KeyError):
            library.delete_item(self.lib, 999)
        self.assertEqual(self.inbox.submit(first, BILI)[0], 200)
        self.sync_page()  # Reads and verifies the checkpoint from a fresh synchronizer.
        self.assertEqual(library.cursor(self.lib), 3)
        self.assertEqual([r["item_id"] for r in library.list_items(self.lib)], [2])
        self.collect(BILI)
        self.collect(BILI)
        self.assertEqual([r["item_id"] for r in library.list_items(self.lib)], [2, 3])
        with library.connection(self.lib) as db:
            rows = db.execute("SELECT item_id FROM submissions ORDER BY source_seq")
            self.assertEqual([row[0] for row in rows], [1, 1, 2, 3, 3])
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "cancelled")

    def test_existing_library_and_restored_snapshot_keep_file(self):
        self.collect(BILI)
        media.save_upload(self.lib, 1, "local.mp4", "full", len(MOVIE), io.BytesIO(MOVIE))
        relative = library.list_items(self.lib)[0]["media"][0]["relative_path"]
        # Simulate an existing installation that has data and lacks the deletion schema.
        with library.connection(self.lib) as db:
            db.executescript("DROP VIEW active_items; DROP TABLE deleted_items;")
        library.initialize(self.lib)
        self.assertEqual(library.list_items(self.lib)[0]["item_id"], 1)
        library.delete_item(self.lib, 1)
        self.assertEqual(library.list_items(self.lib), [])
        self.assertEqual(library.media_path(self.lib, relative).read_bytes(), MOVIE)
        target = self.run_dir / "restored"
        backup.restore(target, backup.create(self.data, self.run_dir / "snapshots"))
        library.initialize(target / "library")
        self.assertEqual(library.list_items(target / "library"), [])
        self.assertEqual(library.cursor(target / "library"), 1)
        self.assertEqual(library.media_path(target / "library", relative).read_bytes(), MOVIE)

    def test_deletion_removes_private_file_and_tracked_sync_copy(self):
        first = self.collect(BILI)
        media.save_upload(self.lib, 1, "local.mp4", "full", len(MOVIE), io.BytesIO(MOVIE))
        relative = library.list_items(self.lib)[0]["media"][0]["relative_path"]
        original = library.media_path(self.lib, relative)
        client = nas_sync.NasSync(self.lib)
        client.destination.mkdir()
        client.configure(str(client.destination), include_existing=True)
        self.assertTrue(client.run_one())
        sync_copy = next(client.destination.iterdir())
        unrelated = client.destination / "其他视频.mp4"
        unrelated.write_bytes(MOVIE)

        remover = media_deletion.MediaDeletion(self.lib)
        self.assertEqual(remover.delete_item(1), {"pending": 0, "protected": 0})
        self.assertFalse(original.exists())
        self.assertFalse(sync_copy.exists())
        self.assertEqual(unrelated.read_bytes(), MOVIE)
        self.assertEqual(remover.delete_item(1), {"pending": 0, "protected": 0})
        self.assertEqual(self.inbox.submit(first, BILI)[0], 200)
        self.sync_page()
        self.assertEqual(library.cursor(self.lib), 1)

        target = self.run_dir / "restored"
        backup.restore(target, backup.create(self.data, self.run_dir / "snapshots"))
        self.assertEqual(library.list_items(target / "library"), [])
        self.assertFalse(library.media_path(target / "library", relative).exists())

    def test_in_use_nas_video_waits_after_restart_and_phone_receipt_stays_deleted(self):
        sync = nas_sync.NasSync(self.lib)
        sync.destination.mkdir()
        sync.configure(str(sync.destination))
        with library.connection(self.lib) as db:
            nas_storage.enable(db, self.lib)
        identifier = str(uuid.uuid4())

        def import_phone():
            return phone_library.import_file(self.lib, identifier, "手机.mp4", len(MOVIE), io.BytesIO(MOVIE))

        receipt = import_phone()
        target = next(sync.destination.iterdir())
        remover = media_deletion.MediaDeletion(self.lib)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("文件正在播放")):
            self.assertEqual(remover.delete_item(receipt["item_id"]), {"pending": 1, "protected": 0})
        self.assertEqual(target.read_bytes(), MOVIE)
        self.assertEqual(library.list_items(self.lib), [])
        with self.assertRaises(KeyError):
            import_phone()

        # This deletion has already been requested, even if the file is still locked.
        copy = self.run_dir / "restored"
        backup.restore(copy, backup.create(self.data, self.run_dir / "snapshots"))
        self.assertFalse((copy / library.NAS_FOLDER / target.name).exists())
        with library.connection(self.lib) as db:
            db.execute("UPDATE media_deletions SET retry_at=0")
        restarted = media_deletion.MediaDeletion(self.lib)
        self.assertTrue(restarted.run_one())
        self.assertFalse(restarted.run_one())
        self.assertFalse(target.exists())
        self.assertEqual(restarted.delete_item(receipt["item_id"]), {"pending": 0, "protected": 0})

    def test_deletion_protects_replaced_file_of_same_size(self):
        self.collect(BILI)
        media.save_upload(self.lib, 1, "local.mp4", "full", len(MOVIE), io.BytesIO(MOVIE))
        relative = library.list_items(self.lib)[0]["media"][0]["relative_path"]
        target = library.media_path(self.lib, relative)
        new_file = MOVIE[::-1]
        target.write_bytes(new_file)
        remover = media_deletion.MediaDeletion(self.lib)
        self.assertEqual(remover.delete_item(1), {"pending": 0, "protected": 1})
        self.assertFalse(remover.run_one())
        self.assertEqual(target.read_bytes(), new_file)

    def test_removal_during_upload_discards_unfinished_import(self):
        self.collect(BILI)

        def remove_while_reading(size):
            library.delete_item(self.lib, 1)
            return MOVIE

        source = Mock()
        source.read.side_effect = remove_while_reading
        with self.assertRaises(KeyError):
            media.save_upload(self.lib, 1, "incoming.mp4", "full", len(MOVIE), source)
        media.recover(self.lib)
        self.assertEqual(list((self.lib / "pending").iterdir()), [])
        self.assertEqual(list((self.lib / "media").iterdir()), [])
        self.assertEqual(library.list_items(self.lib), [])
