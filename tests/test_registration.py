"""Binding lifecycle without a Feishu account or an external request."""

import io
import json
import time
import unittest
from unittest.mock import Mock, patch

from apps.desktop.registration import Registration


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.receiver = Mock()
        self.receiver.status.return_value = {"configured": False}
        self.binding = Registration(self.receiver)

    def run_events(self, *events):
        child = Mock()
        child.stdout = io.BytesIO(b"".join(json.dumps(e).encode("ascii") + b"\n" for e in events))
        child.stdin = io.BytesIO()
        child.poll.return_value = 0
        with patch("apps.desktop.registration.subprocess.Popen", return_value=child):
            self.binding.begin()
        deadline = time.monotonic() + 3
        while self.binding.status()["state"] in ("waiting", "loading") and time.monotonic() < deadline:
            time.sleep(.01)
        return self.binding.status()

    def test_only_confirmed_credentials_reach_receiver(self):
        credentials = {"app_id": "cli_test", "app_secret": "internal-test-key", "owner_open_id": "ou_test"}
        status = self.run_events({"url": "https://open.feishu.cn/example", "expires_in": 60}, credentials)
        self.assertEqual(status["state"], "done")
        self.receiver.configure.assert_called_once_with(credentials)
        self.assertNotIn("internal-test-key", json.dumps(status))
        self.assertNotIn("qr", status)

    def test_rejects_unexpected_authorization_origin(self):
        status = self.run_events({"url": "https://open.feishu.cn.example.invalid/bind", "expires_in": 60})
        self.assertEqual(status["state"], "error")
        self.receiver.configure.assert_not_called()

    def test_does_not_replace_an_existing_binding(self):
        self.receiver.status.return_value = {"configured": True}
        with self.assertRaises(ValueError):
            self.binding.begin()
        self.assertEqual(self.binding.status()["state"], "idle")
