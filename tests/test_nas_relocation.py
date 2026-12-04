import io
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from apps.desktop import library, nas_autopublish, nas_playback, nas_relocation, nas_storage, nas_sync, phone_library


class NasRelocationTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.root = Path(storage.name) / "library"
        phone_library.recover(self.root)
        self.sync = nas_sync.NasSync(self.root)
        self.sync.destination.mkdir()
        self.folder = self.sync.destination / library.NAS_MOBILE_FOLDER
        self.folder.mkdir()
        self.sync.configure(str(self.sync.destination))
        with library.connection(self.root) as db:
            nas_storage.enable(db, self.root)

    def film(self, title):
        payload = b"\x00\x00\x00\x08moov\x00\x00\x00\x09mdatZ"
        result = phone_library.import_file(self.root, str(uuid.uuid4()), title + ".mp4", len(payload), io.BytesIO(payload))
        with library.connection(self.root) as db:
            relative = db.execute("SELECT relative_path FROM media_files WHERE media_id=?",
                                  (result["media_id"],)).fetchone()[0]
        return result, library.media_path(self.root, relative)

    def test_relocation_requires_active_missing_source_and_matching_media(self):
        moved, old = self.film("moved")
        removed, deleted_path = self.film("deleted")
        other, changed = self.film("other")
        duplicate, original = self.film("both")
        nas_autopublish.prepare(self.root)
        with library.connection(self.root) as db:
            db.execute("INSERT INTO deleted_items VALUES(?)", (removed["item_id"],))
        new_path = self.folder / old.name
        old.rename(new_path)
        deleted_path.rename(self.folder / deleted_path.name)
        changed.rename(self.folder / changed.name)
        (self.folder / changed.name).write_bytes(new_path.read_bytes()[:-1] + b"X")
        (self.folder / original.name).write_bytes(original.read_bytes())
        self.assertEqual(nas_relocation.reconcile(self.root), [moved["media_id"]])
        self.assertEqual(nas_relocation.reconcile(self.root), [])
        with library.connection(self.root) as db:
            new_name = library.NAS_MOBILE_FOLDER + "/" + old.name
            self.assertEqual(db.execute("SELECT filename FROM nas_deliveries WHERE media_id=?",
                                        (moved["media_id"],)).fetchone()[0], new_name)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nas_media_paths WHERE relative_path=?",
                                        (library.NAS_PREFIX + new_name,)).fetchone()[0], 1)
            pending = [r[0] for r in db.execute("SELECT media_id FROM nas_mobile_publish_jobs")]
            self.assertEqual(pending, [moved["media_id"]])
        self.assertEqual(self.sync.status()["auto_publish"]["pending"], 1)
        with patch.object(nas_playback, "folder_configured", return_value=True), \
                patch.object(nas_playback, "bind_folder_file") as bind:
            self.assertTrue(self.sync.run_one())
            bind.assert_called_once_with(self.root, moved["media_id"], old.name)
        self.assertEqual(self.sync.status()["auto_publish"]["ready"], 1)
        self.assertTrue(new_path.exists())
        self.assertFalse(old.exists())

    def test_verified_folder_precedes_an_obsolete_single_share(self):
        result, old = self.film("shared")
        mid = result["media_id"]
        nas_autopublish.prepare(self.root)
        old.rename(self.folder / old.name)
        nas_relocation.reconcile(self.root)
        with library.connection(self.root) as db:
            db.execute(nas_playback.SCHEMA)
            db.execute(nas_playback.FOLDER_SCHEMA)
            db.execute(nas_playback.MEMBERS_SCHEMA)
            db.execute("INSERT INTO nas_playback_bindings VALUES(?,?)", (mid, b"old"))
            db.execute("INSERT INTO nas_playback_folder(singleton,folder_name,protected_share) VALUES(1,?,?)",
                       (library.NAS_MOBILE_FOLDER, b"folder"))
            db.execute("INSERT INTO nas_playback_folder_files VALUES(?,?)", (mid, old.name))
        with patch.object(nas_playback, "_resolve_folder", return_value="current") as resolve:
            self.assertEqual(nas_playback.playback(self.root, mid), "current")
            self.assertEqual(resolve.call_args.args[1][1], b"folder")
        with library.connection(self.root) as db:
            db.execute("UPDATE nas_playback_folder SET last_error='目录分享已到期'")
        with patch.object(nas_playback, "_credentials", return_value=("share", "code")), \
                patch.object(nas_playback, "_resolve", return_value="manual"):
            self.assertEqual(nas_playback.playback(self.root, mid), "manual")
        nas_playback._cached.pop((str(self.root), mid), None)
