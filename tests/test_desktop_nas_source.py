import hashlib
import io
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from apps.desktop import library, nas_playback, nas_proof, nas_sync, phone_library


class Reply(io.BytesIO):
    def __init__(self, data, status, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


class DesktopNasSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "library"
        phone_library.recover(self.root)
        content = bytes(range(239)) * 18000
        self.video = b"\x00\x00\x00\x08moov" + (len(content) + 8).to_bytes(4, "big") + b"mdat" + content
        self.mid = phone_library.import_file(self.root, str(uuid.uuid4()), "收藏.mp4", len(self.video),
                                             io.BytesIO(self.video))["media_id"]
        with library.connection(self.root) as db:
            relative = db.execute("SELECT relative_path FROM media_files").fetchone()[0]
            self.path = library.media_path(self.root, relative)
            db.executescript(nas_sync.SCHEMA)
            db.execute(nas_playback.SCHEMA)
            db.execute("INSERT INTO nas_playback_bindings VALUES(?,?)", (self.mid, b"protected"))
            db.execute("INSERT INTO nas_deliveries(media_id,filename,sha256,delivered) VALUES(?,?,?,1)",
                       (self.mid, self.path.name, hashlib.sha256(self.video).hexdigest()))
        self.path.unlink()
        self.url = "https://s1.ugreen.cloud/fixture"
        self.ranges = []
        self.media = self.video
        self.fail_once = None
        self.addCleanup(nas_playback._cached.pop, (str(self.root), self.mid), None)

    def open(self, request, timeout):
        self.assertEqual(request.full_url, self.url)
        header = request.get_header("Range")
        self.ranges.append(header)
        self.assertIsNotNone(header)
        if self.fail_once == header:
            self.fail_once = None
            raise TimeoutError()
        start, end = (int(v) for v in header[6:].split("-"))
        return Reply(self.media[start:end + 1], 206 if start else 200, {"Content-Range":
                     "bytes {}-{}/{}".format(start, end, len(self.media))})

    def play(self):
        with patch.object(nas_playback, "_credentials", return_value=("https://web.ugreen.cloud/s", "code")), \
                patch.object(nas_playback, "_from_page", return_value=self.url), \
                patch.object(nas_proof, "build_opener", return_value=self):
            return nas_playback.playback(self.root, self.mid)

    def test_previous_binding_survives_missing_copy_and_verifies_old_hash_only_once(self):
        desk = nas_playback.desktop_items(self.root, library.list_items(self.root))[0]["media"][0]
        self.assertTrue(desk["available"])
        self.assertFalse(desk["local_available"])
        self.assertEqual(desk["play_url"], "/api/nas-play/{}".format(self.mid))
        public = nas_playback.public_items(self.root, phone_library.list_items(self.root, nas_only=True))
        self.assertEqual(public[0]["media"][0]["play_url"], "/v1/mobile/nas-play/{}".format(self.mid))
        last = "bytes=4194304-{}".format(len(self.video) - 1)
        self.fail_once = last
        self.assertEqual(self.play(), self.url)
        self.assertEqual(self.ranges, ["bytes=4096-8191", "bytes=0-4194303", last, last])
        with library.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT length(sample_sha256) FROM nas_playback_proofs").fetchone()[0], 32)
        self.ranges.clear()
        nas_playback._cached.clear()
        with patch.object(library, "media_path", side_effect=AssertionError("read local source during playback")):
            self.assertEqual(self.play(), self.url)
        self.assertEqual(self.ranges, ["bytes=4096-8191"])
        nas_playback._cached.clear()
        self.media = self.video[:5000] + bytes([self.video[5000] ^ 1]) + self.video[5001:]
        with self.assertRaisesRegex(nas_playback.ShareUnavailable, "内容与收藏不匹配"):
            self.play()

    def test_wrong_remote_with_identical_size_and_range_fails_initial_verification(self):
        self.media = self.video[:-1] + bytes([self.video[-1] ^ 1])
        with self.assertRaisesRegex(nas_playback.ShareUnavailable, "校验记录不一致"):
            self.play()
        with library.connection(self.root) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='nas_playback_proofs'").fetchone())

    def test_existing_original_proves_legacy_sample_without_full_network_transfer(self):
        self.path.write_bytes(self.video)
        self.assertEqual(self.play(), self.url)
        self.assertEqual(self.ranges, ["bytes=4096-8191"])
        self.path.unlink()
        nas_playback._cached.clear()
        self.assertEqual(self.play(), self.url)
        self.assertEqual(self.ranges, ["bytes=4096-8191", "bytes=4096-8191"])

    def test_verifying_one_video_does_not_block_another_or_resolve_the_same_one_twice(self):
        fast = phone_library.import_file(self.root, str(uuid.uuid4()), "second.mp4", len(self.video),
                                         io.BytesIO(self.video))["media_id"]
        with library.connection(self.root) as db:
            db.execute("INSERT INTO nas_playback_bindings VALUES(?,?)", (fast, b"short"))
        self.addCleanup(nas_playback._cached.pop, (str(self.root), fast), None)
        entered, release = Event(), Event()
        resolutions = []
        def resolve(share, code, source, folder=None):
            resolutions.append(share)
            if share == b"protected":
                entered.set()
                self.assertTrue(release.wait(4))
            return self.url
        with patch.object(nas_playback, "_credentials", side_effect=lambda secret: (secret, "")), \
                patch.object(nas_playback, "_resolve", side_effect=resolve), ThreadPoolExecutor(3) as pool:
            slow = pool.submit(nas_playback.playback, self.root, self.mid)
            try:
                self.assertTrue(entered.wait(1))
                same = pool.submit(nas_playback.playback, self.root, self.mid)
                self.assertEqual(pool.submit(nas_playback.playback, self.root, fast).result(2), self.url)
            finally:
                release.set()
            self.assertEqual(slow.result(1), self.url)
            self.assertEqual(same.result(1), self.url)
            self.assertEqual(resolutions, [b"protected", b"short"])


if __name__ == "__main__":
    unittest.main()
