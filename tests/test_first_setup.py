import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apps.desktop import first_setup, library, nas_autopublish, nas_storage
from apps.inbox import public_mobile


class FirstSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data = self.base / "个人片单"
        self.client = self.base / "UGREEN_Nas.exe"
        self.client.write_bytes(b"MZ" + bytes(20))
        self.register = mock.Mock()

    def prepare(self, origin="https://home.example.ts.net"):
        first_setup.prepare(self.data, self.client, origin, self.register)

    def test_new_library_is_ready_and_repeat_cannot_change_settings(self):
        self.prepare()
        self.register.assert_called_once_with(self.data, self.client)
        self.assertEqual(public_mobile.configured_origin(self.data), "https://home.example.ts.net")
        root = self.data / "library"
        with library.connection(root) as db:
            self.assertTrue(nas_storage.enabled(db, root))
        status = nas_autopublish.status(root)
        self.assertTrue(status["prepared"])
        self.assertFalse(status["enabled"])
        self.assertTrue((self.data / library.NAS_FOLDER / library.NAS_MOBILE_FOLDER).is_dir())
        with self.assertRaises(ValueError):
            self.prepare("https://another.example.ts.net")
        self.register.assert_called_once()

    def test_restart_after_failed_registration_retains_folder_and_origin(self):
        self.register.side_effect = OSError("injected failure")
        with self.assertRaises(OSError):
            self.prepare()
        self.register.side_effect = None
        self.prepare("")
        self.assertEqual(self.register.call_count, 2)
        self.assertEqual(public_mobile.configured_origin(self.data), "https://home.example.ts.net")
        self.assertFalse((self.data / first_setup.IN_PROGRESS).exists())

    def test_invalid_inputs_and_existing_collection_are_preserved(self):
        with self.assertRaises(ValueError):
            self.prepare("https://web.ugreen.cloud")
        self.assertFalse(self.data.exists())
        self.data.mkdir()
        original = self.data / "已有视频.mp4"
        original.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(original.read_bytes(), b"keep")
        self.assertEqual(list(self.data.iterdir()), [original])
        self.register.assert_not_called()

    def test_lan_only_and_existing_profile(self):
        with mock.patch.object(first_setup, "registry_value", return_value=self.base / "已有片单"):
            with self.assertRaises(ValueError):
                first_setup.ensure_fresh_profile(self.data)
        self.prepare("")
        self.assertIsNone(public_mobile.configured_origin(self.data))

