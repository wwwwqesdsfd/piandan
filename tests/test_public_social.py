import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from apps.desktop import browser_capture, library, public_social, video_metadata


WORK = "7501234567890123456"
NOTE = "6789abcdef0123456789abcd"
OTHER = "11223344556677889900aabb"
XHS = "https://www.xiaohongshu.com/explore/" + NOTE
VIDEO_URL = "https://sns-video.example.xhscdn.com/assets/example.mp4"


class Response(io.BytesIO):
    def __init__(self, url, content=""):
        super().__init__(content.encode("utf-8"))
        self.url = url

    def geturl(self):
        return self.url


class PublicSocialTests(unittest.TestCase):
    def test_xhs_cn_short_link_reaches_the_right_platform_and_note(self):
        short = "https://xhslink.cn/o/example"
        raw = "湖边的日落 " + short + " 复制后前往【小红书】，好内容不容错过！"
        item = library.describe_share(raw)
        self.assertEqual((item["platform"], item["original_url"], item["title"]),
                         ("xiaohongshu", short, "湖边的日落"))
        self.assertIsNone(library.recognized_url("https://xhslink.cn.other.invalid/o/example"))
        self.assertEqual(browser_capture._platform("xhslink.cn"), "xhs")
        public_social.public_video._check_url(short, video_metadata.SOCIAL_HOSTS["xiaohongshu"])

        def open_note(url, hosts):
            public_social.public_video._check_url(url, hosts)
            return Response(XHS, '<meta property="og:video" content="' + VIDEO_URL + '">')

        with patch.object(public_social.public_video, "open_url", side_effect=open_note), patch.object(
                public_social.public_video, "save_mp4", return_value=Path("original.mp4")) as save:
            result = public_social.try_save(item, short, Path("isolated"), lambda: False)
            self.assertEqual(result, Path("original.mp4"))
            self.assertEqual(save.call_args.args[0], VIDEO_URL)

    def test_douyin_official_iframe_must_identify_the_same_public_video(self):
        official = "https://open.douyin.com/player/video?vid=" + WORK
        work = "https://www.douyin.com/video/" + WORK
        for code, src, expected in (
            (0, official + "&autoplay=0", official + "&autoplay=1"),
            (28003004, "", None),
            (0, official + "1", None),
            (0, official.replace("open.douyin.com", "example.org"), None),
        ):
            packet = json.dumps({"err_no": code, "data": {"iframe_code": '<iframe src="' + src + '"></iframe>'}})
            with self.subTest(code=code, src=src), patch.object(public_social.public_video, "open_url",
                    side_effect=[Response(work), Response(official, packet)]):
                self.assertEqual(public_social.player_url("https://v.douyin.com/example/"), expected)

    def test_only_the_selected_note_media_can_be_saved(self):
        def detail(note_id, kind, addr, **fields):
            return {"note": {"noteId": note_id, "type": kind, "video": {"media": {"stream": {
                "h264": [{"masterUrl": addr}]}}}, **fields}}

        mapping = {OTHER: detail(OTHER, "video", "https://wrong.xhscdn.com/else.mp4"),
                   NOTE: detail(NOTE, "video", VIDEO_URL)}

        def page():
            data = json.dumps({"note": {"noteDetailMap": mapping}, "extra": "undefined"})
            data = data.replace('"extra": "undefined"', '"extra": undefined')
            return '<script>window.__INITIAL_STATE__=' + data + '</script>'

        self.assertEqual(public_social._metadata_media(page(), XHS, "xiaohongshu", NOTE), VIDEO_URL)
        del mapping[NOTE]
        self.assertIsNone(public_social._metadata_media(page(), XHS, "xiaohongshu", NOTE))
        for fields in ({"kind": "normal"}, {"kind": "video", "isPreview": True}):
            mapping[NOTE] = detail(NOTE, addr=VIDEO_URL, **fields)
            html = page() + '<meta property="og:video" content="' + VIDEO_URL + '">'
            self.assertIsNone(public_social._metadata_media(html, XHS, "xiaohongshu", NOTE))

    def test_redirects_canonical_identity_and_media_validation_are_respected(self):
        meta = '<meta property="og:type" content="video"><meta property="og:video" content="' + VIDEO_URL + '">'
        root = Path("isolated")
        for final, html, valid in (
            (XHS, meta, True),
            ("https://www.xiaohongshu.com/explore", meta, False),
            (XHS, '<link rel="canonical" href="/explore/' + OTHER + '">' + meta, False),
            (XHS.replace(NOTE, OTHER), meta, False),
        ):
            with self.subTest(final=final, html=html), patch.object(public_social.public_video, "open_url",
                  return_value=Response(final, html)), patch.object(public_social.public_video, "save_mp4",
                  return_value=root / "original.mp4") as save:
                result = public_social.try_save({"platform": "xiaohongshu"}, XHS, root, lambda: False)
                self.assertEqual(bool(result), valid)
                self.assertEqual(save.called, valid)
                if valid:
                    self.assertEqual(save.call_args.args[:2], (VIDEO_URL, public_social.XHS_CDN))
        with patch.object(public_social.public_video, "open_url", return_value=Response(XHS, meta)), patch.object(
                public_social.public_video, "save_mp4", side_effect=ValueError("音轨缺失")):
            self.assertIsNone(public_social.try_save({"platform": "xiaohongshu"}, XHS, root, lambda: False))
        with self.assertRaises(InterruptedError):
            public_social.try_save({"platform": "xiaohongshu"}, XHS, root, lambda: True)

    def test_only_an_official_login_redirect_signals_an_unsigned_session(self):
        login = "https://www.xiaohongshu.com/login?redirect=%2Fexplore"
        self.assertTrue(public_social.xhs_login_page(login))
        for url in (XHS + "?ref=/login", "https://xhslink.cn/login",
                    "https://www.xiaohongshu.com.invalid/login", "http://www.xiaohongshu.com/login"):
            self.assertFalse(public_social.xhs_login_page(url))
        with patch.object(public_social.public_video, "open_url", return_value=Response(login)), \
                patch.object(public_social.public_video, "save_mp4") as save:
            with self.assertRaises(public_social.XhsPublicLoginPage):
                public_social.try_save({"platform": "xiaohongshu"}, XHS, Path("isolated"), lambda: False)
            save.assert_not_called()
