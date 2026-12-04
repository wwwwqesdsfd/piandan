import io
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from apps.desktop import catalog_metadata, library, media


COVER = ("image/jpeg", b"\xff\xd8\xfftest")
VIDEO = struct.pack(">I4sI4s", 8, b"moov", 9, b"mdat") + b"v"
BILI = "https://www.bilibili.com/video/BV1TESTCASEA"
DOUYIN_SHARE = "复制打开抖音，看看【小林的作品】雨后的城市 https://v.douyin.com/example/"


class CatalogMetadataTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="piandan-metadata-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "library"
        library.initialize(self.root)
        clock = mock.patch.object(catalog_metadata.time, "time", return_value=1500)
        clock.start()
        self.addCleanup(clock.stop)

    def item(self, raw):
        previous = library.cursor(self.root)
        seq = previous + 1
        library.save_page(self.root, previous, [{"seq": seq, "submission_id": str(uuid.uuid4()),
                                                "raw_share_text": raw, "received_at": seq}])
        return library.list_items(self.root)[-1]["item_id"]

    def decorate(self, item_id):
        items = [{"item_id": item_id, "title": "示例"}]
        self.assertIs(catalog_metadata.decorate_items(self.root, items, "/paired/cover/"), items)
        return items[0]

    def test_read_paths_are_optional_and_preserve_visible_order(self):
        first = self.item(DOUYIN_SHARE)
        second = self.item("示例 " + BILI)
        items = [{"item_id": second}, {"item_id": first}]
        self.assertEqual(catalog_metadata.decorate_items(self.root, items, "/api/cover/"),
                         [{"item_id": second}, {"item_id": first, "author": "小林"}])
        self.assertIsNone(catalog_metadata.cover(self.root, first))
        with library.connection(self.root) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_metadata'").fetchone())

    def test_remote_cache_is_reusable_and_only_serves_active_current_source(self):
        item = self.item(DOUYIN_SHARE)
        lookup = mock.Mock(return_value=("来源作者", COVER))
        worker = catalog_metadata.CatalogMetadata(self.root, lookup=lookup)
        self.assertTrue(worker.run_one())
        self.assertFalse(worker.run_one())
        lookup.assert_called_once_with("douyin", "https://v.douyin.com/example/", DOUYIN_SHARE)
        self.assertEqual(self.decorate(item), {"item_id": item, "title": "示例", "author": "来源作者",
                                               "cover_url": "/paired/cover/" + str(item)})
        self.assertEqual(catalog_metadata.cover(self.root, item), COVER)
        restarted = catalog_metadata.CatalogMetadata(self.root, lookup=lookup)
        self.assertFalse(restarted.run_one())
        library.update_details(self.root, item, {"source_url": "https://www.douyin.com/video/12345",
                                                 "content_type": "video"})
        self.assertEqual(self.decorate(item), {"item_id": item, "title": "示例"})
        self.assertIsNone(catalog_metadata.cover(self.root, item))
        self.assertTrue(restarted.run_one())
        self.assertEqual(lookup.call_args.args, ("douyin", "https://www.douyin.com/video/12345", None))
        self.assertEqual(catalog_metadata.cover(self.root, item), COVER)
        library.delete_item(self.root, item)
        self.assertIsNone(catalog_metadata.cover(self.root, item))

    def test_waits_to_retry_and_local_cover_can_fill_the_gap_after_import(self):
        item = self.item("示例 " + BILI)
        lookup = mock.Mock(side_effect=[("保留的作者", None), OSError("temporary platform failure")])
        thumbnail = mock.Mock(return_value=COVER)
        worker = catalog_metadata.CatalogMetadata(self.root, lookup=lookup, thumbnail=thumbnail)
        self.assertTrue(worker.run_one())
        self.assertFalse(worker.run_one())
        self.assertEqual(self.decorate(item)["author"], "保留的作者")
        thumbnail.assert_not_called()

        media_id = media.save_upload(self.root, item, "video.mp4", "full", len(VIDEO), io.BytesIO(VIDEO))
        self.assertTrue(worker.run_one())
        self.assertFalse(worker.run_one())
        path, cancelled = thumbnail.call_args.args
        self.assertEqual(path.read_bytes(), VIDEO)
        self.assertFalse(cancelled())
        self.assertEqual(catalog_metadata.cover(self.root, item), COVER)
        self.assertEqual(self.decorate(item)["author"], "保留的作者")
        self.assertEqual(library.list_items(self.root)[0]["media"][0]["media_id"], media_id)

    def test_local_only_video_is_eligible_after_import(self):
        item = self.item("仅本地")
        lookup = mock.Mock(side_effect=AssertionError("local items have no public metadata"))
        worker = catalog_metadata.CatalogMetadata(self.root, lookup=lookup, thumbnail=mock.Mock(return_value=COVER))
        self.assertFalse(worker.run_one())
        media.save_upload(self.root, item, "video.mp4", "full", len(VIDEO), io.BytesIO(VIDEO))
        self.assertTrue(worker.run_one())
        self.assertFalse(worker.run_one())
        self.assertNotIn("author", self.decorate(item))
        self.assertEqual(catalog_metadata.cover(self.root, item), COVER)
        lookup.assert_not_called()

    def test_deletion_during_lookup_discards_stale_result(self):
        item = self.item(DOUYIN_SHARE)

        def fetch(platform, source, raw):
            library.delete_item(self.root, item)
            return "已删除作者", COVER

        worker = catalog_metadata.CatalogMetadata(self.root, lookup=fetch)
        self.assertTrue(worker.run_one())
        self.assertFalse(worker.run_one())
        self.assertIsNone(catalog_metadata.cover(self.root, item))
        with library.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM catalog_metadata").fetchone()[0], 0)
