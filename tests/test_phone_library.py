import io
import json
import os
import struct
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

import backup
from apps.desktop import library, phone_library, playlist
from apps.inbox.service import create_server


def video(payload):
    return struct.pack(">I4sI4s", 8, b"moov", len(payload) + 8, b"mdat") + payload


class PhoneLibraryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="phone-library-")
        self.addCleanup(folder.cleanup)
        temp = mock.patch.dict(os.environ, {key: folder.name for key in ("TEMP", "TMP", "TMPDIR")})
        temp.start()
        self.addCleanup(temp.stop)
        self.work = Path(folder.name)
        self.root = self.work / "data" / "library"
        phone_library.recover(self.root)
        self.uid = str(uuid.uuid4())
        self.movie = video(b"one")

    def upload(self, *, key=None, data=None, name="电影.mp4"):
        payload = data if data is not None else self.movie
        return phone_library.import_file(self.root, key or self.uid, name, len(payload), io.BytesIO(payload))

    def test_concurrent_idempotent_retries_and_deleted_receipt(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: self.upload(), range(6)))
        result = responses[0]
        self.assertTrue(all(r == result for r in responses))
        item, = phone_library.list_items(self.root)
        self.assertEqual(set(item), {"item_id", "title", "platform", "content_type", "watch_state",
                                     "last_position_seconds", "recording_state", "media", "nas_files"})
        self.assertEqual(item["nas_files"], [])
        self.assertEqual(item["title"], "电影")
        self.assertEqual(item["recording_state"], "done")
        self.assertEqual(item["media"], [{"media_id": result["media_id"], "coverage": "full",
                                         "byte_size": len(self.movie),
                                         "play_url": "/v1/mobile/media/{}".format(result["media_id"])}])
        self.assertEqual(library.cursor(self.root), 0)
        with library.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM submissions").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.upload(data=video(b"two"))
        library.delete_item(self.root, result["item_id"])
        with self.assertRaises(KeyError):
            self.upload()
        self.assertEqual(phone_library.list_items(self.root), [])
        self.assertNotEqual(self.upload(key=str(uuid.uuid4()))["item_id"], result["item_id"])
        self.assertEqual(list((self.root / "pending").iterdir()), [])

    def test_failed_or_truncated_transfer_never_becomes_an_item(self):
        with self.assertRaises(ValueError):
            self.upload(name="..\\no.mp4")
        with self.assertRaises(ValueError):
            self.upload(key=self.uid + " ")
        with self.assertRaises(ValueError):
            self.upload(data=b"not media")
        with self.assertRaises(ValueError):
            phone_library.import_file(self.root, self.uid, "test.mp4", 100, io.BytesIO(self.movie))
        self.assertEqual(phone_library.list_items(self.root), [])
        self.assertEqual(list((self.root / "pending").iterdir()), [])

    def test_phone_session_shares_desktop_queue_progress_and_submission_receipts(self):
        server = create_server(self.work / "inbox", port=0, library_dir=self.root)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def call(path, data=None, **headers):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                if data is None:
                    conn.request("GET", path, headers=headers)
                else:
                    headers.setdefault("X-Library-Request", "1")
                    headers["Content-Type"] = "application/json"
                    conn.request("POST", path, json.dumps(data).encode(), headers)
                response = conn.getresponse()
                return response.status, json.load(response), response.getheader("Set-Cookie")
            finally:
                conn.close()

        queue = "/v1/mobile/playlist"
        watch = "/v1/mobile/items/1/watch"
        submit = "/v1/mobile/submissions"
        payload = {"submission_id": self.uid, "raw_share_text": "https://b23.tv/example"}
        self.assertEqual(call(queue)[0], 401)
        self.assertEqual(call(queue, {"action": "remove", "item_id": 1})[0], 401)
        self.assertEqual(call(watch, {"watch_state": "watched"})[0], 401)
        self.assertEqual(call(submit, payload, Authorization="Bearer " + server.inbox.submit_token)[0], 401)
        status, _, cookie = call("/v1/mobile/session", {}, Authorization="Bearer " + server.phone_token)
        self.assertEqual(status, 200)
        paired = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(call(submit, payload, Origin="https://external.invalid", **paired)[0], 403)
        self.assertEqual(call(submit, payload, **paired, **{"X-Library-Request": ""})[0], 403)
        code, receipt, _ = call(submit, payload, **paired)
        self.assertEqual(code, 201)
        self.assertEqual(call("/v1/submissions", payload, Authorization="Bearer " + server.inbox.submit_token)[:2],
                         (200, receipt))

        first = self.upload()["item_id"]
        second = self.upload(key=str(uuid.uuid4()), name="另一条.mp4")["item_id"]
        third = self.upload(key=str(uuid.uuid4()), name="第三条.mp4")["item_id"]
        ids = [first, second, third]
        self.assertEqual(call(queue, **paired)[1], {"item_ids": ids, "auto_add": True})
        desktop_order = [third, first, second]
        self.assertEqual(playlist.reorder(self.root, desktop_order), desktop_order)
        self.assertEqual(call(queue, {"action": "reorder", "item_ids": ids[::-1],
                                     "expected_item_ids": ids}, **paired)[0], 409)
        self.assertEqual(playlist.state(self.root), desktop_order)
        for _ in range(2):
            self.assertEqual(call(queue, {"action": "reorder", "item_ids": ids[::-1],
                                         "expected_item_ids": desktop_order}, **paired)[1]["item_ids"], ids[::-1])
        self.assertEqual(call(queue, {"action": "remove", "item_id": first}, **paired)[0], 200)
        self.assertEqual(playlist.state(self.root), [third, second])
        self.assertEqual(call(queue, {"action": "add", "item_id": first}, **paired)[0], 200)
        self.assertEqual(playlist.state(self.root), [third, second, first])
        self.assertEqual(call(watch, {"watch_state": "watching", "last_position_seconds": 19}, **paired)[0], 200)
        self.assertEqual(library.list_items(self.root)[0]["last_position_seconds"], 19)
        library.update_watch(self.root, first, {"watch_state": "watched", "last_position_seconds": 0})
        item = next(i for i in call("/v1/mobile/items", **paired)[1]["items"] if i["item_id"] == first)
        self.assertEqual((item["watch_state"], item["last_position_seconds"]), ("watched", 0))
        self.assertEqual(call("/v1/mobile/logout", {}, **paired)[0], 200)
        self.assertEqual(call(submit, payload, **paired)[0], 401)

    def test_recovery_after_rename_before_commit_and_restored_snapshot(self):
        real = os.replace

        def interrupt(source, target):
            real(source, target)
            raise OSError("simulated interruption after rename")

        with mock.patch.object(phone_library.os, "replace", interrupt), self.assertRaises(OSError):
            self.upload()
        self.assertEqual(library.list_items(self.root), [])
        phone_library.recover(self.root)
        saved = self.upload()
        self.assertEqual(len(phone_library.list_items(self.root)), 1)
        snap = backup.create(self.root.parent, self.work / "snapshots")
        restored = self.work / "restore"
        backup.restore(restored, snap)
        self.root = restored / "library"
        phone_library.recover(self.root)
        self.assertEqual(self.upload(), saved)
        item, = library.list_items(self.root)
        media, = item["media"]
        self.assertEqual(library.media_path(self.root, media["relative_path"]).read_bytes(), self.movie)

    def test_latest_first_and_restore_missing_file_on_identical_retry(self):
        first = self.upload()
        second = self.upload(key=str(uuid.uuid4()), data=video(b"second"), name="新素材.MP4")
        self.assertEqual([r["item_id"] for r in phone_library.list_items(self.root)],
                         [second["item_id"], first["item_id"]])
        local = library.list_items(self.root)[0]["media"][0]
        target = library.media_path(self.root, local["relative_path"])
        target.unlink()
        self.assertEqual(phone_library.list_items(self.root)[1]["media"], [])
        self.assertEqual(self.upload(), first)
        self.assertEqual(target.read_bytes(), self.movie)

    def test_display_title_recovers_old_share_without_exposing_source_text(self):
        share = "【手机端标题】 https://www.bilibili.com/video/BV1TESTCASEB"
        library.save_page(self.root, 0, [
            {"seq": 1, "submission_id": str(uuid.uuid4()), "raw_share_text": share, "received_at": 1}
        ])
        with library.connection(self.root) as db:
            db.execute("UPDATE items SET title='�'")
        item, = phone_library.list_items(self.root)
        self.assertEqual(item["title"], "手机端标题")
        self.assertNotIn("raw_share_text", item)

    def test_restored_unpublished_receipt_can_be_sent_again(self):
        with mock.patch.object(phone_library, "_publish", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.upload()
        self.assertEqual(library.list_items(self.root), [])
        snap = backup.create(self.root.parent, self.work / "snapshots")
        restored = self.work / "restored"
        backup.restore(restored, snap)
        self.root = restored / "library"
        phone_library.recover(self.root)
        result = self.upload()
        self.assertEqual([item["item_id"] for item in phone_library.list_items(self.root)], [result["item_id"]])
