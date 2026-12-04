import io
import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch

from apps.desktop import feishu, library, nas_playback, phone_library


class NasPlaybackTests(unittest.TestCase):
    def test_expiry_interprets_only_provider_labels(self):
        observed = date(2026, 12, 14)
        created = "分享时间:2026-12-03"
        def parse(text):
            return nas_playback._provider_expiry({"expiration": text, "created": created}, observed)
        self.assertEqual(parse("19天后失效"), ("2027-01-02", True))
        self.assertEqual(parse("有效期：30天"), ("2027-01-02", True))
        self.assertEqual(parse("2027年1月2日到期"), ("2027-01-02", False))
        self.assertIsNone(parse("文件有效"))

    def test_legacy_binding_and_expiry_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            share = "https://web.ugreen.cloud/#/example"
            folder = library.NAS_MOBILE_FOLDER
            self.assertIsNone(nas_playback.folder_share_info(root))
            with library.connection(root) as db:
                db.execute(nas_playback.FOLDER_SCHEMA)
                db.execute("INSERT INTO nas_playback_folder VALUES(1,?,?,?)", (folder, b'["url","code"]', ""))
            info = lambda: nas_playback.folder_share_info(root)
            self.assertEqual(info(), {"expires_on": None, "needs_renewal": False, "estimated": False})
            with patch.object(feishu, "protect", side_effect=lambda value, decrypt=False: value), \
                    patch.object(nas_playback, "_from_page", return_value=("2027-01-02", True)) as remote:
                self.assertEqual(nas_playback.refresh_folder_expiry(root)["expires_on"], "2027-01-02")
                self.assertTrue(info()["estimated"])
                nas_playback.configure_folder(root, folder, share, "abcd", "2027-01-03")
                self.assertEqual(info(), {"expires_on": "2027-01-03", "needs_renewal": False, "estimated": False})
                remote.return_value = ("2027-01-05", False)
                nas_playback.configure_folder(root, folder, share, "abcd", "2027-01-03")
                self.assertEqual(info()["expires_on"], "2027-01-05")
                with self.assertRaises(ValueError):
                    nas_playback.configure_folder(root, folder, share, "abcd", "2026-02-29")
                self.assertEqual(info()["expires_on"], "2027-01-05")
                with library.connection(root) as db:
                    db.execute("UPDATE nas_playback_folder SET last_error='quota used'")
                self.assertTrue(info()["needs_renewal"])
                remote.return_value = None
                nas_playback.configure_folder(root, folder, share, "abcd")
                self.assertEqual(info(), {"expires_on": None, "needs_renewal": False, "estimated": False})

    def test_folder_membership_expiry_and_renewal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "library"
            root.mkdir()
            folder = "手机播放"
            destination = root.parent / library.NAS_FOLDER / folder
            destination.mkdir(parents=True)
            phone_library.recover(root)
            movie = b"\x00\x00\x00\x08moov\x00\x00\x00\x09mdatA"
            item = phone_library.import_file(root, str(uuid.uuid4()), "new.mp4", len(movie), io.BytesIO(movie))
            media_id = item["media_id"]
            with library.connection(root) as db:
                db.execute("UPDATE media_files SET relative_path=? WHERE media_id=?",
                           ("nas/手机播放/new.mp4", media_id))
            (destination / "new.mp4").write_bytes(movie)
            share = "https://web.ugreen.cloud/#/example"
            resolver = nas_playback
            with patch.object(feishu, "protect", side_effect=lambda value, decrypt=False: value), \
                    patch.object(resolver, "_from_page", return_value=None):
                resolver.configure_folder(root, folder, share, "abcd")
                catalog = lambda: resolver.public_items(root, phone_library.list_items(root))[0]
                self.assertTrue(catalog()["nas_auto_pending"])
                self.assertEqual(catalog()["media"], [])
                with patch.object(resolver, "_resolve", side_effect=resolver.ShareUnavailable("sync")):
                    with self.assertRaises(resolver.ShareUnavailable):
                        resolver.bind_folder_file(root, media_id, "new.mp4")
                    self.assertEqual(resolver.folder_error(root), "")
                    self.assertNotIn(media_id, resolver.bound_ids(root))
                with patch.object(resolver, "_resolve", return_value="https://s1.ugreen.cloud/demo") as resolve:
                    resolver.bind_folder_file(root, media_id, "new.mp4")
                    self.assertEqual(resolve.call_args.args[-1], folder)
                self.assertIn(media_id, resolver.bound_ids(root))
                self.assertNotIn("nas_auto_pending", catalog())
                with patch.object(resolver, "_from_page", side_effect=resolver.ShareUnavailable("denied")):
                    with self.assertRaises(resolver.ShareUnavailable):
                        resolver.configure_folder(root, folder, share, "bad")
                resolver._cached.pop((str(root), media_id), None)
                with patch.object(resolver, "_resolve", side_effect=resolver.FolderShareExpired("renew")) as resolve:
                    for _ in range(2):
                        with self.assertRaises(resolver.FolderShareExpired):
                            resolver.playback(root, media_id)
                    resolve.assert_called_once()
                    self.assertEqual(resolve.call_args.args[1], "abcd")
                    self.assertEqual(resolver.folder_error(root), "renew")
                resolver.configure_folder(root, folder, share, "new")
                self.assertFalse(resolver.folder_error(root))
                with patch.object(resolver, "_resolve", return_value="https://s2.ugreen.cloud/demo") as resolve:
                    self.assertEqual(resolver.playback(root, media_id), "https://s2.ugreen.cloud/demo")
                    self.assertEqual(resolve.call_args.args[1], "new")
                    resolve.assert_called_once()
                resolver._cached.pop((str(root), media_id), None)

    def test_rejects_nonofficial_and_private_urls(self):
        for value in ("http://s4.ugreen.cloud/a", "https://s4.ugreen.cloud.evil/a",
                      "https://s4.ugreen.cloud:9000/a", "https://192.168.1.1/file",
                      "https://u@s4.ugreen.cloud/file", "https://web.ugreen.cloud/share"):
            self.assertFalse(nas_playback.official_url(value, media=True))
        self.assertTrue(nas_playback.official_url("https://s4.ugreen.cloud/file?q=a", media=True))

    def test_catalog_returns_only_bound_nas_endpoints_and_never_exposes_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            phone_library.recover(root)
            movie = b"\x00\x00\x00\x08moov\x00\x00\x00\x09mdatA"
            def upload(name):
                return phone_library.import_file(root, str(uuid.uuid4()), name, len(movie), io.BytesIO(movie))["media_id"]
            allowed, other = upload("example.mp4"), upload("private.mp4")
            # The operator has selected exactly one file. Its share is checked before publishing.
            with patch.object(nas_playback, "_resolve", return_value="https://s1.ugreen.cloud/file"), \
                    patch.object(feishu, "protect", side_effect=lambda value, decrypt=False: value):
                nas_playback.bind(root, allowed, "https://web.ugreen.cloud/file", "secret")
                self.assertEqual(nas_playback.playback(root, allowed), "https://s1.ugreen.cloud/file")
            items = nas_playback.public_items(root, phone_library.list_items(root))
            self.assertEqual([f["play_url"] for row in items for f in row["media"]],
                             ["/v1/mobile/nas-play/" + str(allowed)])
            self.assertEqual(sum(bool(row["nas_unbound"]) for row in items), 1)
            self.assertNotIn("secret", str(items))
            with self.assertRaises(KeyError):
                nas_playback.playback(root, other)


if __name__ == "__main__":
    unittest.main()
