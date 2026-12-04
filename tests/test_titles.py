"""Visible titles omit platform share text and retain the original submission."""

import tempfile
import unittest
import uuid
from pathlib import Path

from apps.desktop import library


class TitleTests(unittest.TestCase):
    def test_shares_keep_only_the_caption(self):
        cases = [
            ("【如何修一台收音机？-哔哩哔哩】 https://b23.tv/test", "如何修一台收音机？"),
            ("0.43 复制打开抖音，看看【小林的作品】雨后的城市！ # 街拍 # 下雨 ... "
             "https://v.douyin.com/test/ hkV:/ :tM 05/18 a@w.Gz", "雨后的城市！"),
            ("3.10 复制打开抖音，看看【课代表的视频】会动的折纸！ https://v.douyin.com/test/ "
             "05/18 dxB:/ b@q.Pn", "会动的折纸！"),
            ("复制打开抖音，看看【作者的作品】# 雨天摄影 https://v.douyin.com/test/ abc:/ 06/12 b@q.Pn", "雨天摄影"),
            ("旧照片怎么整理？\nhttps://xhslink.com/a/test\n复制本条信息，打开【小红书】查看笔记！", "旧照片怎么整理？"),
            ("%E6%88%B7%E5%A4%96%E7%94%B5%E6%BA%90 &amp; 相机 https://b23.tv/test", "户外电源 & 相机"),
        ]
        for share, title in cases:
            with self.subTest(title=title):
                self.assertEqual(library.describe_share(share)["title"], title)
                self.assertEqual(library.display_title(title, share), title)

    def test_title_falls_back_when_the_share_only_has_a_link_or_labels(self):
        for share in ("https://b23.tv/test", "%68%74%74%70%73%3A%2F%2Fb23.tv/test",
                      "复制打开抖音，看看【作者的作品】# 摄影 # 雨天 https://v.douyin.com/test/ abc:/ 06/12 b@q.Pn",
                      "\ufeff\ufffd\u200b"):
            with self.subTest(share=share):
                self.assertEqual(library.describe_share(share)["title"], library.UNTITLED)
        self.assertEqual(library.display_title("未命名收藏", "家常菜"), "家常菜")

    def test_local_title_keeps_real_punctuation_and_symbols(self):
        for title in ("C# 初学者的 100% 实操", "【活动名】开幕式", "研究抖音 - 哔哩哔哩", "👩‍🔬 🧪"):
            self.assertEqual(library.display_title(title), title)

    def test_legacy_title_is_cleaned_for_display_without_modifying_data(self):
        with tempfile.TemporaryDirectory(prefix="piandan-title-") as stage:
            root = Path(stage) / "library"
            library.initialize(root)
            raw = "2.04 复制打开抖音，看看【北方的作品】池边影子 https://v.douyin.com/test/ swq:/ :zZ 05/18 t@S.Wx"
            old = "2.04 复制打开抖音，看看【北方的作品】池边影子 swq:/ :zZ 05/18 t@S.Wx"
            library.save_page(root, 0, [dict(submission_id=str(uuid.uuid4()), seq=1, raw_share_text=raw, received_at=1)])
            with library.connection(root) as db:
                db.execute("UPDATE items SET title=?", (old,))
            item, = library.list_items(root)
            self.assertEqual(item["title"], "池边影子")
            self.assertEqual(item["raw_share_text"], raw)
            with library.connection(root) as db:
                self.assertEqual(db.execute("SELECT title FROM items").fetchone()[0], old)
