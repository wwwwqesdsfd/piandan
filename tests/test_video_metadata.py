import json
import unittest
from email.message import Message
from io import BytesIO
from unittest.mock import patch
from urllib.error import URLError

from apps.desktop import public_video, video_metadata


BILI_ID = "BV1TESTCASEA"
BILI = "https://www.bilibili.com/video/" + BILI_ID
DOUYIN = "https://www.douyin.com/video/7501234567890123456"
SHARE = "4.2 复制打开抖音，看看【作者甲的作品】标题 " + DOUYIN
NOTE = "6789abcdef0123456789abcd"
OTHER = "11223344556677889900aabb"
XHS = "https://www.xiaohongshu.com/explore/" + NOTE
JPEG = b"\xff\xd8\xff\xe0fake-jpeg-content-for-test\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\nmetadata fixture"


class Response(BytesIO):
    def __init__(self, url, content, mime=None, length=None):
        super().__init__(content.encode() if isinstance(content, str) else content)
        self.url = url
        self.headers = Message()
        if mime:
            self.headers["Content-Type"] = mime
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def geturl(self):
        return self.url


class MetadataTests(unittest.TestCase):
    def test_share_author_is_explicit_and_keeps_readable_name(self):
        self.assertEqual(video_metadata.share_author(SHARE), "作者甲")
        self.assertEqual(video_metadata.share_author(SHARE.replace("作者甲", "R&amp;D 陈")), "R&D 陈")
        self.assertIsNone(video_metadata.share_author("旁观者谈【作者甲的作品】"))
        self.assertIsNone(video_metadata.share_author(SHARE.replace("作者甲", "https://unrelated.invalid/")))

    def test_bili_uses_identity_scoped_owner_and_https_cover(self):
        image = "https://i0.hdslb.com/bfs/example.jpg"
        view = {"bvid": BILI_ID, "owner": {"name": "B 站作者"}, "pic": image.replace("https:", "http:"),
                "pages": [{"page": 2, "first_frame": image}]}
        with patch.object(public_video, "_bili_api", return_value=view), \
                patch.object(public_video, "open_url", return_value=Response(image, JPEG, "image/jpeg")) as fetch:
            self.assertEqual(video_metadata.lookup("bilibili", BILI), ("B 站作者", ("image/jpeg", JPEG)))
            self.assertEqual(fetch.call_args.args[:2], (image, video_metadata.COVER_HOSTS["bilibili"]))
            self.assertEqual(video_metadata.lookup("bilibili", BILI + "?p=3"), (None, None))
        with patch.object(public_video, "_bili_api", return_value={**view, "bvid": "different"}), \
                patch.object(public_video, "open_url") as fetch:
            self.assertEqual(video_metadata.lookup("bilibili", BILI), (None, None))
            fetch.assert_not_called()

    def test_douyin_public_meta_and_share_fallback(self):
        image = "https://p1.douyinpic.com/cover.png"
        body = '<meta property="og:image" content="' + image + '">'
        with patch.object(public_video, "open_url", side_effect=[
                Response(DOUYIN, body), Response(image, PNG, "image/png")]):
            self.assertEqual(video_metadata.lookup("douyin", DOUYIN, SHARE), ("作者甲", ("image/png", PNG)))
        unrelated = DOUYIN + "0"
        with patch.object(public_video, "open_url", return_value=Response(unrelated, body)) as fetch:
            self.assertEqual(video_metadata.lookup("douyin", DOUYIN, SHARE), ("作者甲", None))
            self.assertEqual(fetch.call_count, 1)
        with patch.object(public_video, "open_url", side_effect=URLError("temporary")):
            with self.assertRaises(URLError):
                video_metadata.lookup("douyin", DOUYIN, SHARE)

    def test_xhs_only_reads_requested_note_and_rejects_mismatched_note(self):
        cover = "https://sns.xhscdn.com/cover.png"
        mapping = {OTHER: {"note": {"noteId": OTHER, "user": {"nickname": "其他作者"}}},
                   NOTE: {"note": {"noteId": NOTE, "user": {"nickname": "笔记作者"},
                                   "imageList": [{"urlDefault": cover}]}}}

        def markup():
            return "<script>window.__INITIAL_STATE__=" + json.dumps({"note": {"noteDetailMap": mapping}}) + "</script>"

        with patch.object(public_video, "open_url", side_effect=[
                Response(XHS, markup()), Response(cover, PNG, "image/png")]):
            self.assertEqual(video_metadata.lookup("xiaohongshu", XHS), ("笔记作者", ("image/png", PNG)))
        mapping[NOTE]["note"]["noteId"] = OTHER
        with patch.object(public_video, "open_url", return_value=Response(XHS, markup())) as fetch:
            self.assertEqual(video_metadata.lookup("xiaohongshu", XHS), (None, None))
            self.assertEqual(fetch.call_count, 1)

    def test_cover_type_magic_and_limit_are_checked(self):
        image = "https://i0.hdslb.com/bfs/example.jpg"
        for data, mime, length in (
            (b"<svg/>", "image/svg+xml", None),
            (b"<html>unavailable</html>", "image/jpeg", None),
            (PNG, "image/jpeg", None),
            (JPEG, "image/jpeg", video_metadata.MAX_COVER_BYTES + 1),
            (JPEG + bytes(video_metadata.MAX_COVER_BYTES), "image/jpeg", None),
        ):
            with self.subTest(mime=mime, length=length), patch.object(
                    public_video, "open_url", return_value=Response(image, data, mime, length)):
                self.assertIsNone(video_metadata._read_cover(image, "bilibili", BILI))
        self.assertIsNone(video_metadata._read_cover("https://127.0.0.1/cover.jpg", "bilibili", BILI))


if __name__ == "__main__":
    unittest.main()
