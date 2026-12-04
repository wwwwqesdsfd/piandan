"""Offline workflow regressions. HTTP requests go only to a temporary loopback server."""

import io
import json
import os
import struct
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import backup
from apps.desktop import library, media, nas_playback
from apps.desktop.service import Handler as DesktopHandler
from apps.desktop.sync import InboxUnavailable, Synchronizer
from apps.inbox.service import create_server


BILI = "https://www.bilibili.com/video/BV1TESTCASEA"
DOUYIN = "https://www.douyin.com/video/123456789"
# Minimal container for testing file publication; these tests do not exercise a codec.
CONTAINER = struct.pack(">I4sI4s", 8, b"moov", 8, b"mdat")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        parent = Path(tempfile.gettempdir())
        parent.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = tempfile.TemporaryDirectory(prefix="pvl-workflow-test-", dir=str(parent))
        self.run_dir = Path(temp.name)
        self.assertEqual(self.run_dir.resolve().parent, parent.resolve())
        stack.callback(lambda: self.assertFalse(self.run_dir.exists(), "测试临时目录仍然存在"))
        stack.enter_context(temp)
        stack.enter_context(mock.patch.dict(os.environ, {k: temp.name for k in ("TEMP", "TMP", "TMPDIR")}))
        stack.enter_context(mock.patch.object(tempfile, "tempdir", temp.name))
        self.data = self.run_dir / "source"
        self.lib = self.data / "library"
        library.initialize(self.lib)
        self.box, self.sync, self.url = self.start_inbox(self.data)

    def start_inbox(self, root):
        server = create_server(root / "inbox", port=0)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:{}".format(server.server_port)
        return server.inbox, Synchronizer(root / "library", url, root / "inbox" / "sync.token"), url

    def post(self, uid, text, token):
        payload = json.dumps({"submission_id": uid, "raw_share_text": text}).encode("utf-8")
        req = Request(self.url + "/v1/submissions", data=payload,
                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        try:
            response = urlopen(req, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def add(self, text, box=None):
        return (box or self.box).submit(str(uuid.uuid4()), text)[1]["seq"]

    def import_file(self, kind):
        return media.save_upload(self.lib, 1, "example.mp4", kind, len(CONTAINER), io.BytesIO(CONTAINER))

    def test_xhs_login_opens_only_from_the_desktop_app(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), DesktopHandler) as desk:
            host = "127.0.0.1:{}".format(desk.server_port)
            desk.hosts = {host}
            desk.recording = mock.Mock()
            desk.recording.xhs_waiting_count.return_value = 2
            session = desk.recording.xhs_session
            session.status.return_value = {"state": "idle"}
            session.open_login.return_value = {"state": "opening"}
            thread = threading.Thread(target=desk.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            url = "http://" + host + "/api/xhs-session"
            headers = {"Content-Type": "application/json", "X-Library-Request": "1"}
            try:
                with urlopen(url, timeout=3) as response:
                    self.assertEqual(json.load(response), {"state": "idle", "waiting_count": 2})
                for extra in ({"Origin": "https://outside.example"}, {"X-Library-Request": ""}):
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(Request(url + "/open", data=b"{}", headers={**headers, **extra}), timeout=3)
                    with rejected.exception as response:
                        self.assertEqual(response.status, 403)
                with self.assertRaises(HTTPError) as phone:
                    urlopen(Request(self.url + "/api/xhs-session/open", data=b"{}", headers=headers), timeout=3)
                with phone.exception as response:
                    self.assertEqual(response.status, 404)
                session.open_login.assert_not_called()
                with urlopen(Request(url + "/open", data=b"{}", headers=headers), timeout=3) as response:
                    self.assertEqual(json.load(response), {"state": "opening", "waiting_count": 2})
                session.open_login.assert_called_once_with()
            finally:
                desk.shutdown()
                thread.join()

    def test_desktop_nas_share_is_guarded_and_never_echoes_credentials(self):
        self.add(BILI)
        self.sync.once()
        media_id = self.import_file("full")
        with ThreadingHTTPServer(("127.0.0.1", 0), DesktopHandler) as desk:
            host = "127.0.0.1:{}".format(desk.server_port)
            desk.root = self.lib
            desk.hosts = {host}
            desk.recording = mock.Mock(items=lambda: library.list_items(self.lib))
            thread = threading.Thread(target=desk.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            url = "http://" + host + "/api/media/{}/nas-share".format(media_id)
            data = {"share_url": "https://web.ugreen.cloud/web/#/example-secret", "code": "Ab12"}
            headers = {"Content-Type": "application/json", "X-Library-Request": "1"}

            def post(**extra):
                req = Request(url, data=json.dumps(data).encode(), headers={**headers, **extra})
                try:
                    res = urlopen(req, timeout=3)
                except HTTPError as exc:
                    res = exc
                with res:
                    body = res.read()
                    for value in data.values():
                        self.assertNotIn(value.encode(), body)
                    return res.status, json.loads(body)

            try:
                with mock.patch.object(nas_playback, "bind") as bind:
                    self.assertEqual(post(Origin="https://outside.example")[0], 403)
                    self.assertEqual(post(**{"X-Library-Request": ""})[0], 403)
                    bind.assert_not_called()
                    self.assertEqual(post(), (200, {"ok": True}))
                    bind.assert_called_once_with(self.lib, media_id, data["share_url"], data["code"])
                    bind.side_effect = nas_playback.ShareUnavailable("绿联分享已过期")
                    self.assertEqual(post(), (422, {"error": "绿联分享已过期"}))
                with library.connection(self.lib) as db:
                    db.execute(nas_playback.SCHEMA)
                    db.execute("INSERT INTO nas_playback_bindings VALUES (?,?)", (media_id, b"opaque"))
                with urlopen("http://" + host + "/api/items", timeout=3) as res:
                    body = res.read()
                    file = json.loads(body)["items"][0]["media"][0]
                    self.assertTrue(file["nas_bound"])
                    self.assertEqual(file["playback_source"], "nas")
                    self.assertNotIn(b"opaque", body)
                address = "http://" + host + file["play_url"]
                with mock.patch.object(nas_playback, "playback", return_value="https://s1.ugreen.cloud/media") as resolve:
                    for denied in ({}, {**headers, "Origin": "https://outside.example"}):
                        with self.assertRaises(HTTPError) as rejected:
                            urlopen(Request(address, headers=denied), timeout=3)
                        self.assertEqual(rejected.exception.code, 403)
                        rejected.exception.close()
                    resolve.assert_not_called()
                    with urlopen(Request(address, headers=headers), timeout=3) as res:
                        self.assertEqual(json.load(res), {"url": "https://s1.ugreen.cloud/media"})
                    resolve.side_effect = nas_playback.ShareUnavailable("绿联未找到文件")
                    with self.assertRaises(HTTPError) as missing:
                        urlopen(Request(address, headers=headers), timeout=3)
                    with missing.exception as res:
                        self.assertEqual((res.code, json.load(res)), (503, {"error": "绿联未找到文件"}))
            finally:
                desk.shutdown()
                thread.join()

    def test_concurrent_submission_retries_and_permissions(self):
        uid = str(uuid.uuid4())
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.post(uid, DOUYIN, self.box.submit_token), range(8)))
        self.assertEqual(sorted(code for code, _ in results), [200] * 7 + [201])
        self.assertEqual({record["seq"] for _, record in results}, {1})
        self.assertEqual(self.post(uid, BILI, self.box.submit_token)[0], 409)
        self.assertEqual(self.post(uid, DOUYIN, self.box.sync_token)[0], 401)
        self.sync.once()
        self.assertEqual(self.post(uid, DOUYIN, self.box.submit_token)[0], 200)

    def test_sync_preserves_bilibili_parts_and_raw_shares(self):
        shares = [BILI + "?p=2&t=9", BILI + "?p=2&t=9", BILI + "?p=3", DOUYIN]
        for share in shares:
            self.add(share)
        self.assertEqual(self.sync.once(), {"imported": 4, "last_seq": 4})
        self.assertEqual(self.sync.once()["imported"], 0)
        items = library.list_items(self.lib)
        self.assertEqual(len(items), 3)
        self.assertEqual([(v["selected_part"], v["start_seconds"]) for v in items[:2]], [(2, 9), (3, 0)])
        with library.connection(self.lib) as db:
            saved = db.execute("SELECT raw_share_text FROM submissions ORDER BY source_seq")
            self.assertEqual([row[0] for row in saved], shares)

    def test_old_local_cursor_reports_history_gap(self):
        self.add(DOUYIN)
        self.sync.once()
        old_library = self.run_dir / "old-library"
        library.initialize(old_library)
        stale = Synchronizer(old_library, self.url, self.data / "inbox/sync.token")
        with self.assertRaises(InboxUnavailable):
            stale.once()
        self.assertEqual(library.cursor(old_library), 0)
        self.assertEqual(library.list_items(old_library), [])

    def test_mispaired_inbox_keeps_its_unconsumed_shares(self):
        shared_id = str(uuid.uuid4())
        self.add(BILI)
        self.box.submit(shared_id, DOUYIN)
        self.sync.once()
        for count in (0, 2, 3):
            with self.subTest(foreign_count=count):
                foreign = self.run_dir / ("other-" + str(count))
                other, _, url = self.start_inbox(foreign)
                if count:
                    self.add("a different first share", other)
                    # Even an identical receipt at the cursor cannot hide a different earlier share.
                    other.submit(shared_id, DOUYIN)
                if count == 3:
                    self.add("a third share", other)
                client = Synchronizer(self.lib, url, foreign / "inbox/sync.token")
                with self.assertRaises(InboxUnavailable):
                    client.once()
                remaining = other.page(0, 10)
                self.assertEqual(remaining["acknowledged_through"], 0)
                self.assertEqual(len(remaining["submissions"]), count)
                self.assertEqual(library.cursor(self.lib), 2)

    def test_ack_proof_is_rechecked_before_clearing_text(self):
        self.add(BILI)
        other, _, url = self.start_inbox(self.run_dir / "other")
        self.add(DOUYIN, other)
        client = Synchronizer(self.lib, url, self.run_dir / "other/inbox/sync.token")
        old_proof = self.box.page(1, 10)["checkpoint"]
        for body in ({"through_seq": 1}, {"through_seq": 1, "checkpoint": old_proof}):
            with self.assertRaises(InboxUnavailable):
                client.call("/v1/ack", body)
        self.assertEqual(other.page(0, 10)["submissions"][0]["raw_share_text"], DOUYIN)

    def test_unresolved_short_link_does_not_merge_two_explicit_shares(self):
        text = "今天稍后看 https://b23.tv/example"
        self.add(text)
        self.add(text)
        self.sync.once()
        items = library.list_items(self.lib)
        self.assertEqual(len(items), 2)
        self.assertTrue(all(v["raw_share_text"] == text and v["identity_key"] is None for v in items))

    def test_media_full_and_clip_are_distinct_and_reimport_is_idempotent(self):
        self.add(DOUYIN)
        self.sync.once()
        full, clip = self.import_file("full"), self.import_file("clip")
        self.assertNotEqual(full, clip)
        self.assertEqual(full, self.import_file("full"))
        files = library.list_items(self.lib)[0]["media"]
        self.assertEqual([v["coverage"] for v in files], ["full", "clip"])
        for record in files:
            self.assertTrue(record["available"])
            self.assertEqual(library.media_path(self.lib, record["relative_path"]).read_bytes(), CONTAINER)

    def test_local_snapshot_restores_pending_shares_and_new_submissions(self):
        self.add(DOUYIN)
        library.save_page(self.lib, 0, self.box.page(0, 10)["submissions"])  # Local commit before ACK.
        self.add(BILI)
        self.import_file("full")
        library.update_watch(self.lib, 1, {"watch_state": "watching", "last_position_seconds": 3})
        snapshot = backup.create(self.data, self.run_dir / "snapshots")
        self.assertEqual(list(snapshot.rglob("*.token")), [])
        target = self.run_dir / "restored"
        backup.restore(target, snapshot)
        restored, sync, _ = self.start_inbox(target)
        self.assertNotEqual(restored.sync_token, self.box.sync_token)
        self.assertEqual(self.add("https://www.xiaohongshu.com/explore/example", restored), 3)
        self.assertEqual(sync.once(), {"imported": 2, "last_seq": 3})
        self.assertEqual(sync.once()["imported"], 0)
        first = library.list_items(target / "library")[0]
        self.assertEqual(first["last_position_seconds"], 3)
        self.assertTrue(first["media"][0]["available"])

    def test_restore_rejects_corruption_and_preserves_existing_directory(self):
        self.add(DOUYIN)
        self.sync.once()
        self.import_file("full")
        snap = backup.create(self.data, self.run_dir / "snapshots")
        with self.assertRaises(ValueError):
            backup.restore(self.data, snap)
        target = self.run_dir / "empty"
        target.mkdir()
        next((snap / "library/media").rglob("*.mp4")).write_bytes(b"?" * len(CONTAINER))
        with self.assertRaises(ValueError):
            backup.restore(target, snap)
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(library.cursor(self.lib), 1)

    def test_snapshot_preserves_mixed_private_and_nas_media_locations(self):
        self.add(DOUYIN)
        self.sync.once()
        full = self.import_file("full")
        self.import_file("clip")
        sync_folder = self.data / "NAS同步"
        sync_folder.mkdir()
        sync_name = "片单 - 样片 [001].mp4"
        with library.connection(self.lib) as db:
            previous = db.execute("SELECT relative_path FROM media_files WHERE media_id=?", (full,)).fetchone()[0]
            library.media_path(self.lib, previous).rename(sync_folder / sync_name)
            db.execute("UPDATE media_files SET relative_path=? WHERE media_id=?", ("nas/" + sync_name, full))

        with self.assertRaisesRegex(ValueError, "NAS 同步目录"):
            backup.create(self.data, sync_folder / "snapshots")
        snapshot = backup.create(self.data, self.run_dir / "snapshots")
        logical = "library/media/nas/" + sync_name
        self.assertEqual(backup.read_manifest(snapshot)["files"][logical]["bytes"], len(CONTAINER))
        self.assertEqual((snapshot / logical).read_bytes(), CONTAINER)

        target = self.run_dir / "restored-nas"
        backup.restore(target, snapshot)
        self.assertEqual((target / "NAS同步" / sync_name).read_bytes(), CONTAINER)
        self.assertFalse((target / logical).exists())
        self.assertEqual(len(list((target / "library/media").rglob("*.mp4"))), 1)


if __name__ == "__main__":
    unittest.main()
