"""Playback order stays independent of the saved collection."""

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from apps.desktop import library, playlist


class PlaylistTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="piandan-playlist-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "library"
        library.initialize(self.root)
        playlist.initialize(self.root)
        with library.connection(self.root) as db:
            db.executemany("INSERT INTO items(title) VALUES (?)", [(title,) for title in ("甲", "乙", "丙")])

    def test_defaults_reorder_remove_and_add_again_keeps_collection(self):
        self.assertEqual(playlist.state(self.root), [1, 2, 3])
        self.assertEqual(playlist.reorder(self.root, [2, 3, 1]), [2, 3, 1])
        self.assertEqual(playlist.remove(self.root, 2), [3, 1])
        self.assertEqual(playlist.remove(self.root, 2), [3, 1])
        playlist.initialize(self.root)
        self.assertEqual(playlist.state(self.root), [3, 1])
        self.assertEqual(playlist.add(self.root, 2), [3, 1, 2])
        self.assertEqual(playlist.state(self.root), [3, 1, 2])
        self.assertEqual([item["item_id"] for item in library.list_items(self.root)], [1, 2, 3])

    def test_initialize_appends_unlisted_favorites_without_changing_legacy_order(self):
        with library.connection(self.root) as db:
            db.execute("DROP TABLE playlist_exclusions")
            db.executemany("INSERT INTO playlist_entries(position,item_id) VALUES (?,?)", [(1, 3), (2, 1)])
            db.execute("INSERT INTO items(title,created_at) VALUES ('旧收藏',1)")
            db.execute("INSERT INTO items(title,content_type) VALUES ('图文','image_text')")
        playlist.initialize(self.root)
        self.assertEqual(playlist.state(self.root), [3, 1, 4, 2])
        with self.assertRaises(ValueError):
            playlist.add(self.root, 5)
        with library.connection(self.root) as db:
            db.execute("INSERT INTO items(title,created_at) VALUES ('新收藏',2)")
        self.assertEqual(playlist.state(self.root), [3, 1, 4, 2, 6])

    def test_changed_membership_and_invalid_order_do_not_lose_items(self):
        self.assertEqual(playlist.reorder(self.root, [3, 1, 2]), [3, 1, 2])
        for order in ([1, 1], [True, 2], [2**63], "1,2"):
            with self.subTest(order=order), self.assertRaises(ValueError):
                playlist.reorder(self.root, order)
        with library.connection(self.root) as db:
            db.execute("INSERT INTO items(title) VALUES ('新收藏')")
        with self.assertRaises(playlist.PlaylistChanged):
            playlist.reorder(self.root, [2, 1, 3])
        self.assertEqual(playlist.state(self.root), [3, 1, 2, 4])
        library.delete_item(self.root, 2)
        self.assertEqual(playlist.state(self.root), [3, 1, 4])
        with self.assertRaises(playlist.PlaylistChanged):
            playlist.reorder(self.root, [3, 2, 1, 4])
        with self.assertRaises(KeyError):
            playlist.add(self.root, 2)
        self.assertEqual(playlist.reorder(self.root, [4, 3, 1]), [4, 3, 1])

    def test_concurrent_adds_keep_each_item_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda item_id: playlist.add(self.root, item_id), [1, 2, 2, 3]))
        self.assertCountEqual(playlist.state(self.root), [1, 2, 3])

    def test_auto_add_only_affects_new_favorites_and_survives_restart(self):
        self.assertTrue(playlist.snapshot(self.root)["auto_add"])
        playlist.reorder(self.root, [3, 1, 2])
        playlist.remove(self.root, 1)
        with library.connection(self.root) as db:
            db.execute("INSERT INTO items(title) VALUES ('关闭前收藏')")
        self.assertEqual(playlist.set_auto_add(self.root, False),
                         {"item_ids": [3, 2, 4], "auto_add": False})
        with library.connection(self.root) as db:
            db.execute("INSERT INTO items(title) VALUES ('手选视频')")
        playlist.initialize(self.root)
        self.assertEqual(playlist.snapshot(self.root), {"item_ids": [3, 2, 4], "auto_add": False})
        self.assertEqual(playlist.add(self.root, 5), [3, 2, 4, 5])
        with library.connection(self.root) as db:
            db.execute("INSERT INTO items(title) VALUES ('开启前收藏')")
        self.assertEqual(playlist.set_auto_add(self.root, True)["item_ids"], [3, 2, 4, 5])
        with library.connection(self.root) as db:
            db.execute("INSERT INTO items(title) VALUES ('开启后收藏')")
        self.assertEqual(playlist.state(self.root), [3, 2, 4, 5, 7])
        self.assertEqual(len(library.list_items(self.root)), 7)
        with self.assertRaises(ValueError):
            playlist.set_auto_add(self.root, "false")

    def test_http_exposes_order_and_rejects_stale_reorder(self):
        from apps.desktop.service import Handler

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.root = self.root
            host = "127.0.0.1:{}".format(server.server_port)
            server.hosts = {host}
            address = "http://" + host + "/api/playlist"
            thread = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
            thread.start()

            def send(body):
                request = Request(address, data=json.dumps(body).encode(), headers={
                    "Content-Type": "application/json",
                    "X-Library-Request": "1",
                })
                with urlopen(request, timeout=3) as response:
                    return json.load(response)["item_ids"]

            try:
                with urlopen(address, timeout=3) as response:
                    self.assertEqual(json.load(response), {"item_ids": [1, 2, 3], "auto_add": True})
                self.assertEqual(send({"action": "set_auto_add", "enabled": False}), [1, 2, 3])
                self.assertEqual(send({"action": "remove", "item_id": 3}), [1, 2])
                with self.assertRaises(HTTPError) as invalid:
                    send({"action": "reorder", "item_ids": [2]})
                self.assertEqual(invalid.exception.code, 409)
                invalid.exception.close()
                self.assertEqual(send({"action": "reorder", "item_ids": [2, 1]}), [2, 1])
                with urlopen(address, timeout=3) as response:
                    self.assertEqual(json.load(response), {"item_ids": [2, 1], "auto_add": False})
            finally:
                server.shutdown()
                thread.join()
