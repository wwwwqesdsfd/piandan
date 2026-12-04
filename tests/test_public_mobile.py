import json
import tempfile
import threading
import unittest
import uuid
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from apps.desktop import library, pairing
from apps.desktop.recording_queue import KEY_PREFIX, RecordingQueue
from apps.inbox import public_mobile
from apps.inbox.service import create_server, create_public_mobile_server


class PublicMobileTests(unittest.TestCase):
    def test_public_pairing_and_scoped_routes(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            with create_server(data / "inbox", port=0, library_dir=data / "library") as inbox:
                origin = "https://phone.example.test"
                with create_public_mobile_server(inbox, origin, port=0) as gateway:
                    thread = threading.Thread(target=gateway.serve_forever, args=(.02,), daemon=True)
                    thread.start()
                    try:
                        self.check_gateway(data, inbox, gateway.server_port, origin)
                    finally:
                        gateway.shutdown()
                        thread.join()

    def check_gateway(self, data, inbox, port, origin):
        def request(method, path, headers=None, body=None):
            fields = {"Host": urlsplit(origin).netloc, "Origin": origin, "X-Library-Request": "1"}
            fields.update(headers or {})
            if body is not None:
                fields["Content-Type"] = "application/json"
            with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                conn.request(method, path, json.dumps(body) if body is not None else None, fields)
                reply = conn.getresponse()
                return reply.status, reply.read(), reply.getheader("Set-Cookie")

        self.assertEqual(request("GET", "/mobile/")[0], 200)
        self.assertEqual(request("GET", "/mobile/", {"Host": "127.0.0.1:" + str(port)})[0], 403)
        for path in ("/v1/mobile/items", "/v1/mobile/playlist", "/v1/mobile/nas-play/1"):
            self.assertEqual(request("GET", path)[0], 401)

        session = "/v1/mobile/session"
        def exchange(key, **headers):
            return request("POST", session, {"Authorization": "Bearer " + key, **headers})

        self.assertEqual(exchange(inbox.phone_token)[0], 401)
        with mock.patch.object(pairing, "lan_addresses", return_value=[]):
            options = pairing.phone_pairing("http://127.0.0.1:8781", data / "inbox" / "submit.token",
                                           True, data / "inbox" / "phone.token", origin)
        entry, = options["entries"]
        fragment = parse_qs(urlsplit(entry["url"]).fragment)
        self.assertEqual(set(fragment), {"library"})
        key, = fragment["library"]
        self.assertNotEqual(key, inbox.phone_token)
        self.assertEqual(entry["address"], origin)
        self.assertEqual(exchange(key, Origin="https://unrelated.example")[0], 403)
        status, _, cookie = exchange(key)
        self.assertEqual(status, 200)
        for part in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(part, cookie)
        self.assertEqual(exchange(key)[0], 401)
        expired = public_mobile.issue_pairing(inbox.inbox.db_path)
        with closing(inbox.inbox.connect()) as db, db:
            db.execute("UPDATE public_phone_pairing SET expires=0")
        self.assertEqual(exchange(expired)[0], 401)
        paired = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(request("GET", "/v1/mobile/items", paired)[0], 200)
        with library.connection(data / "library") as db:
            item = db.execute("INSERT INTO items(content_type,title) VALUES('video','待保存测试')").lastrowid
        retry = "/v1/mobile/items/{}/record".format(item)
        self.assertEqual(request("POST", retry, body={})[0], 401)
        self.assertEqual(request("POST", retry, paired, {"url": "https://example.test/video"})[0], 400)
        self.assertEqual(request("POST", retry, paired, {})[0], 200)
        with library.connection(data / "library") as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE request_key=?",
                                        (KEY_PREFIX + str(item),)).fetchone()[0], "pending")
        RecordingQueue(data / "library").set_enabled(False)
        self.assertEqual(request("POST", retry, paired, {})[0], 409)
        payload = {"submission_id": str(uuid.uuid4()), "raw_share_text": "https://b23.tv/example"}
        self.assertEqual(request("POST", "/v1/mobile/submissions", paired, payload)[0], 201)
        for method, path in (("GET", "/api/pairing"), ("GET", "/v1/submissions"),
                             ("POST", "/v1/submissions"), ("POST", "/v1/ack"),
                             ("GET", "/v1/mobile/media/1"), ("POST", "/v1/mobile/import")):
            self.assertEqual(request(method, path, paired)[0], 404)
        self.assertEqual(request("POST", "/v1/mobile/logout", paired)[0], 200)
        self.assertEqual(request("GET", "/v1/mobile/items", paired)[0], 401)


if __name__ == "__main__":
    unittest.main()
