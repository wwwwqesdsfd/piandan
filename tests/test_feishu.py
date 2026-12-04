import asyncio
import base64
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from types import SimpleNamespace
from unittest import mock

from apps.desktop import feishu, feishu_worker, library
from apps.desktop.sync import Synchronizer
from apps.inbox.service import create_server


class FeishuTests(unittest.TestCase):
    def setUp(self):
        path = tempfile.TemporaryDirectory(prefix="feishu-case-")
        self.addCleanup(path.cleanup)
        env = mock.patch.dict(os.environ, {key: path.name for key in ("TEMP", "TMP", "TMPDIR")})
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(path.name)
        self.lib = self.root / "library"
        library.initialize(self.lib)
        feishu.init_pending(self.lib)
        self.box = create_server(self.root / "inbox", port=0)
        thread = threading.Thread(target=self.box.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.box.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.box.shutdown)
        self.url = "http://127.0.0.1:" + str(self.box.server_port)
        self.token = self.root / "inbox/submit.token"
        self.app = "cli_testapp"

    def event(self, text="标题 https://b23.tv/testclip"):
        message = SimpleNamespace(chat_type="p2p", message_type="text", message_id="om_test",
                                  content=json.dumps({"text": text}))
        sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))
        return SimpleNamespace(header=SimpleNamespace(app_id=self.app),
                               event=SimpleNamespace(message=message, sender=sender))

    def test_durable_retry_and_replay_after_ack(self):
        event = self.event()
        for _ in range(2):
            self.assertTrue(feishu_worker.collect(event, self.app, self.lib, "ou_owner"))
        wrong = self.root / "wrong.token"
        wrong.write_text("invalid", encoding="utf-8")
        with self.assertRaises(HTTPError):
            feishu.deliver_one(self.lib, self.url, wrong)
        sync = Synchronizer(self.lib, self.url, self.root / "inbox/sync.token")
        self.assertIsNotNone(feishu.deliver_one(self.lib, self.url, self.token))
        self.assertIsNone(feishu.deliver_one(self.lib, self.url, self.token))
        self.assertEqual(sync.once()["imported"], 1)
        self.assertTrue(feishu_worker.collect(event, self.app, self.lib))
        self.assertIsNone(feishu.deliver_one(self.lib, self.url, self.token))
        self.assertEqual(sync.once()["imported"], 0)
        self.assertEqual(len(library.list_items(self.lib)), 1)

    def test_ignores_group_cards_other_senders_and_unrelated_text(self):
        event = self.event()
        self.assertFalse(feishu_worker.collect(event, self.app, self.lib, "ou_other"))
        self.assertFalse(feishu_worker.collect(event, "cli_wrong", self.lib))
        for field, value in (("chat_type", "group"), ("message_type", "post"), ("content", "[]")):
            event = self.event()
            setattr(event.event.message, field, value)
            self.assertFalse(feishu_worker.collect(event, self.app, self.lib))
        self.assertFalse(feishu_worker.collect(self.event("https://example.org/"), self.app, self.lib))
        self.assertIsNone(feishu.deliver_one(self.lib, self.url, self.token))

    def test_receiver_discharges_committed_events_after_restart(self):
        self.assertTrue(feishu_worker.collect(self.event(), self.app, self.lib))
        receiver = feishu.FeishuReceiver(self.lib, self.url, self.token)
        receiver.start()
        try:
            until = time.monotonic() + 4
            while receiver.status()["last_received_at"] is None and time.monotonic() < until:
                time.sleep(.02)
            self.assertEqual(receiver.status()["state"], "disabled")
            self.assertIsNotNone(receiver.status()["last_received_at"])
        finally:
            receiver.close()
        self.assertTrue(all(not thread.is_alive() for thread in receiver.threads))

    def test_post_links_reach_library(self):
        post = {"title": "稍后看", "content": [[{"tag": "text", "text": "好看"},
            {"tag": "a", "text": "打开视频", "href": "http://xhslink.com/o/example"}],
            [{"tag": "img", "image_key": "https://example.org/ignore"}]]}
        for index, document in enumerate((post, {"zh_cn": post, "en_us": post},
                {"content": [[{"tag": "md", "text": "[推荐](https://b23.tv/example)"}]]})):
            event = self.event()
            message = event.event.message
            message.message_id = "om_post_" + str(index)
            message.message_type = "post"
            message.content = json.dumps(document)
            self.assertTrue(feishu_worker.collect(event, self.app, self.lib, "ou_owner"))
            self.assertIsNotNone(feishu.deliver_one(self.lib, self.url, self.token))
        sync = Synchronizer(self.lib, self.url, self.root / "inbox/sync.token")
        self.assertEqual(sync.once()["imported"], 3)
        items = library.list_items(self.lib)
        self.assertEqual([item["original_url"] for item in items],
                         ["https://xhslink.com/o/example"] * 2 + ["https://b23.tv/example"])

    def test_only_private_bot_events_have_redacted_diagnostics(self):
        notes = []
        event = self.event()
        def attempt():
            self.assertFalse(feishu_worker.collect(event, self.app, self.lib, "ou_owner", notes.append))

        event.event.message.chat_type = "group"
        attempt()
        event.event.message.chat_type = "p2p"
        event.header.app_id = "cli_other"
        attempt()
        event.header.app_id = self.app
        event.event.sender.sender_type = "app"
        attempt()
        self.assertEqual(notes, ["callback_filtered"] * 3)
        notes.clear()
        event.event.sender.sender_type = "user"
        event.event.sender.sender_id.open_id = "ou_other"
        attempt()
        event.event.sender.sender_id.open_id = "ou_owner"
        event.event.message.message_type = "image"
        attempt()
        event.event.message.message_type = "post"
        event.event.message.content = json.dumps({"content": [[{"tag":"a", "text":"https://b23.tv/example",
                                                                "href":"https://example.org/"}]]})
        attempt()
        event.event.message.content = "{broken"
        attempt()
        self.assertEqual(notes, ["ignored_owner", "unsupported_type", "no_link", "malformed"])

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "requires distribution's official Feishu SDK")
    def test_official_dispatcher_delivers_a_v2_direct_message(self):
        import lark_oapi as lark
        accepted = []

        def handle(event):
            accepted.append(feishu_worker.collect(event, self.app, self.lib, "ou_owner"))

        handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(handle).build()
        data = {"schema": "2.0", "header": {"app_id": self.app, "event_id": "test-event-1",
                "event_type": "im.message.receive_v1"}, "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
                    "message": {"chat_type": "p2p", "message_type": "text", "message_id": "om_sdk",
                                "content": json.dumps({"text": "https://v.douyin.com/testclip/"})}}}
        handler.do_without_validation(json.dumps(data).encode())
        data["header"]["event_id"] = "test-event-2"
        data["event"]["message"].update(message_type="post", message_id="om_sdk_post",
            content=json.dumps({"content": [[{"tag": "a", "href": "https://b23.tv/sdk-test"}]]}))
        handler.do_without_validation(json.dumps(data).encode())
        self.assertEqual(accepted, [True, True])
        self.assertIsNotNone(feishu.deliver_one(self.lib, self.url, self.token))
        self.assertIsNotNone(feishu.deliver_one(self.lib, self.url, self.token))

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "requires distribution's official Feishu SDK")
    def test_wire_diagnostics_preserve_acks_and_keep_payloads_private(self):
        import lark_oapi as lark
        from lark_oapi.ws.client import Frame, FrameType, MessageType
        from lark_oapi.ws.const import HEADER_TYPE, HEADER_MESSAGE_ID, HEADER_TRACE_ID, HEADER_SUM, HEADER_SEQ

        def callback(event):
            feishu_worker.on_share_event(event, self.app, self.lib, "ou_owner")

        handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(callback).build()

        class OfflineClient(feishu_worker.TransportDiagnostics, lark.ws.Client):
            def __init__(self):
                self._event_handler = feishu_worker.DiagnosticDispatcher(handler)
                self._conn_id = ""
                self.acks = []

            async def _write_message(self, data):
                ack = Frame()
                ack.ParseFromString(data)
                self.acks.append(json.loads(ack.payload)["code"])

        client = OfflineClient()

        def packet(kind, subtype, document=None):
            frame = Frame()
            frame.method, frame.SeqID, frame.LogID, frame.service = kind.value, 0, 0, 1
            for key, value in ((HEADER_TYPE, subtype.value), (HEADER_MESSAGE_ID, "private-message-id"),
                               (HEADER_TRACE_ID, "private-trace"), (HEADER_SUM, "1"), (HEADER_SEQ, "0")):
                header = frame.headers.add()
                header.key, header.value = key, value
            frame.payload = json.dumps(document).encode() if document else b""
            return frame.SerializeToString()

        event = {"schema": "2.0", "header": {"app_id": self.app, "event_type": "im.message.receive_v1"},
                 "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
                           "message": {"message_id": "om_private", "chat_type": "p2p", "message_type": "text",
                                       "content": json.dumps({"text": "personal title https://b23.tv/test"})}}}
        notes = []
        with mock.patch.object(feishu_worker, "notify", notes.append), mock.patch("lark_oapi.ws.client.logger"):
            asyncio.run(client._handle_message(packet(FrameType.CONTROL, MessageType.PONG)))
            asyncio.run(client._handle_message(packet(FrameType.DATA, MessageType.EVENT, event)))
            event["event"]["message"]["chat_type"] = "group"
            asyncio.run(client._handle_message(packet(FrameType.DATA, MessageType.EVENT, event)))
            event["header"]["event_type"] = "unknown.event"
            asyncio.run(client._handle_message(packet(FrameType.DATA, MessageType.EVENT, event)))
        self.assertEqual(client.acks, [200, 200, 500])
        self.assertEqual(notes, ["transport_pong", "transport_data", "callback_received", "queued",
                                 "transport_data", "callback_received", "callback_filtered",
                                 "transport_data", "dispatch_failed"])

    @unittest.skipUnless(os.name == "nt", "credentials use Windows DPAPI")
    def test_credentials_protected_and_sender_binding_retained(self):
        receiver = feishu.FeishuReceiver(self.lib, self.url, self.token)
        secret = "fictional-for-local-test"
        status = receiver.configure({"app_id": self.app, "app_secret": secret, "owner_open_id": "ou_one"})
        self.assertTrue(status["enabled"])
        self.assertNotIn(secret, receiver.path.read_text(encoding="utf-8"))
        self.assertNotIn("ou_one", json.dumps(status))
        receiver.configure({"enabled": False})
        receiver = feishu.FeishuReceiver(self.lib, self.url, self.token)
        self.assertEqual(receiver.owner, "ou_one")
        self.assertFalse(receiver.status()["enabled"])
        self.assertEqual(feishu.protect(base64.b64decode(receiver.sealed), decrypt=True).decode(), secret)
        receiver.configure({"app_id": "cli_second", "app_secret": secret})
        self.assertEqual(receiver.owner, "")
