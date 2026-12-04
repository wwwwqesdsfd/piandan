import io
import os
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from apps.desktop import library, media, nas_migrate, nas_storage, nas_sync


class NasMigrationTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="piandan-nas-move-test-")
        self.addCleanup(work.cleanup)
        env = mock.patch.dict(os.environ, {key: work.name for key in ("TEMP", "TMP", "TMPDIR")})
        env.start()
        self.addCleanup(env.stop)
        self.data = Path(work.name)
        self.root = self.data / "library"
        self.destination = self.data / nas_sync.FOLDER
        library.initialize(self.root)
        self.destination.mkdir()
        nas_sync.NasSync(self.root).configure(str(self.destination))

    @staticmethod
    def movie(payload):
        return struct.pack(">I4sI4s", 8, b"moov", len(payload) + 8, b"mdat") + payload

    def add_video(self, payload):
        seq = library.cursor(self.root)
        library.save_page(self.root, seq, [{"seq": seq + 1, "submission_id": str(uuid.uuid4()),
                                           "received_at": seq + 1, "raw_share_text": "视频 " + str(seq + 1)}])
        item_id = library.list_items(self.root)[-1]["item_id"]
        media_id = media.save_upload(self.root, item_id, "origin.mp4", "full", len(payload), io.BytesIO(payload))
        return item_id, media_id, self.path(media_id)

    def path(self, media_id):
        with library.connection(self.root) as db:
            relative = db.execute("SELECT relative_path FROM media_files WHERE media_id=?", (media_id,)).fetchone()[0]
        return library.media_path(self.root, relative)

    def test_resumes_cleanup_after_switch_and_adopts_existing_verified_copy(self):
        adopted_movie = self.movie(b"existing")
        new_movie = self.movie(b"new")
        trash_movie = self.movie(b"deleted")
        _, adopted, old_adopted = self.add_video(adopted_movie)
        _, moved, old_moved = self.add_video(new_movie)
        removed_item, removed, old_removed = self.add_video(trash_movie)
        library.delete_item(self.root, removed_item)
        existing = self.destination / "已有.mp4"
        existing.write_bytes(adopted_movie)
        existing_inode = existing.stat().st_ino

        with mock.patch.object(nas_migrate, "_cleanup_one", side_effect=PermissionError("sync scan")):
            with self.assertRaisesRegex(ValueError, "去重中断"):
                nas_migrate.migrate(self.data, {adopted: existing.name})
        self.assertEqual(self.path(adopted), existing)
        self.assertTrue(old_adopted.is_file())
        self.assertTrue(os.path.samefile(self.path(moved), old_moved))

        result = nas_migrate.migrate(self.data, {adopted: existing.name})
        self.assertEqual(result, {"moved": 0, "cleaned": 2})
        self.assertFalse(old_adopted.exists())
        self.assertFalse(old_moved.exists())
        self.assertEqual(existing.stat().st_ino, existing_inode)
        self.assertEqual(self.path(adopted).read_bytes(), adopted_movie)
        self.assertEqual(self.path(moved).read_bytes(), new_movie)
        self.assertEqual(self.path(removed), old_removed)
        self.assertEqual(old_removed.read_bytes(), trash_movie)
        self.assertEqual(nas_migrate.migrate(self.data, {}), {"moved": 0, "cleaned": 0})

    def test_refuses_existing_candidate_with_wrong_content(self):
        video = self.movie(b"right")
        _, media_id, original = self.add_video(video)
        candidate = self.destination / "冲突.mp4"
        other = self.movie(b"wrong")
        candidate.write_bytes(other)

        with self.assertRaisesRegex(ValueError, "校验失败"):
            nas_migrate.migrate(self.data, {media_id: candidate.name})
        self.assertEqual(self.path(media_id), original)
        self.assertEqual(original.read_bytes(), video)
        self.assertEqual(candidate.read_bytes(), other)
