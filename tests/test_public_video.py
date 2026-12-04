"""Offline verification of MP4 metadata and public Bilibili part selection."""

import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request

from apps.desktop import public_video


BVID = "BV1TESTCASEA"
WORK = "https://www.bilibili.com/video/" + BVID
CDN = "https://media.bilivideo.com/part2.mp4"


def box(name, *contents):
    data = b"".join(contents)
    return struct.pack(">I4s", len(data) + 8, name) + data


def track(handler, seconds, codec, version=0):
    # Media header v1 uses 64-bit creation, modification and duration fields.
    times = struct.pack(">IQQIQ", 1 << 24, 0, 0, 1000, seconds * 1000) if version else (
        struct.pack(">IIIII", 0, 0, 0, 1000, seconds * 1000))
    description = box(b"stsd", struct.pack(">II", 0, 1), box(codec, b"\0" * 16))
    return box(b"trak", box(b"mdia", box(b"mdhd", times, b"\0" * 4),
                            box(b"hdlr", b"\0" * 8, handler, b"\0" * 13),
                            box(b"minf", box(b"stbl", description))))


def movie(*tracks):
    # Structural fixture for the archive validator. Decoding is covered by the headless recording test.
    return box(b"moov", *tracks) + box(b"mdat", b"sample payload")


class Response(io.BytesIO):
    status = 200

    def __init__(self, body, url):
        super().__init__(body)
        self.url = url
        self.headers = {"Content-Length": str(len(body))}

    def geturl(self):
        return self.url


class PublicVideoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="piandan-public-video-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "source.mp4"
        self.video = track(b"vide", 60, b"avc1", version=1)
        self.audio = track(b"soun", 60, b"mp4a")

    def test_full_duration_in_both_header_versions_and_tracks(self):
        self.path.write_bytes(movie(self.video, self.audio))
        public_video.check_mp4(self.path, duration=60)
        for tracks in ((self.video,), (self.audio,), (self.video, track(b"soun", 1, b"mp4a")),
                       (track(b"vide", 10, b"avc1"), self.audio)):
            with self.subTest(track_count=len(tracks)):
                self.path.write_bytes(movie(*tracks))
                with self.assertRaises(ValueError):
                    public_video.check_mp4(self.path, duration=60)

    def test_protected_incomplete_or_damaged_file_is_rejected(self):
        valid = movie(self.video, self.audio)
        for name, content in (
            ("video-encryption", movie(track(b"vide", 60, b"encv"), self.audio)),
            ("audio-encryption", movie(self.video, track(b"soun", 60, b"enca"))),
            ("movie-protection", movie(self.video, self.audio, box(b"pssh", b"key"))),
            ("file-protection", valid + box(b"pssh", b"key")),
            ("missing-data", box(b"moov", self.video, self.audio)),
            ("truncated-payload", valid[:-1]),
            ("truncated-box-header", valid + b"\0\0\0"),
        ):
            with self.subTest(name=name):
                self.path.write_bytes(content)
                with self.assertRaises(ValueError):
                    public_video.check_mp4(self.path, duration=60)

    def test_only_platform_hosts_are_accepted_at_every_redirect(self):
        with mock.patch.object(public_video, "build_opener") as opener:
            public_video.open_url(WORK, public_video.BILI)
            redirect, = (handler for handler in opener.call_args.args if isinstance(handler, HTTPRedirectHandler))
            original = Request(WORK)
            same_platform = "https://m.bilibili.com/video/" + BVID
            self.assertEqual(redirect.redirect_request(original, None, 302, "", {}, same_platform).full_url,
                             same_platform)
            for invalid in ("https://bilibili.com.example.invalid/a", "http://m.bilibili.com/a",
                            "https://www.bilibili.com@external.invalid/a", "https://127.0.0.1/a"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    redirect.redirect_request(original, None, 302, "", {}, invalid)

    def test_selected_part_drives_player_request_and_file_validation(self):
        data = movie(self.video, self.audio)
        page = {"bvid": BVID, "pages": [{"page": 1, "duration": 20, "cid": 41},
                                        {"page": 2, "duration": 60, "cid": 42}]}
        rendition = {"durl": [{"url": CDN, "size": len(data), "length": 60000}]}
        short = "https://b23.tv/example"
        fetched = []

        def open_fixture(url, allowed, headers=None, timeout=12):
            parts = urlsplit(url)
            if url == short:
                return Response(b"", WORK + "?p=2")
            if parts.path == "/x/web-interface/view":
                self.assertEqual(parse_qs(parts.query)["bvid"], [BVID])
                payload = page
            elif parts.path == "/x/player/playurl":
                self.assertEqual(parse_qs(parts.query)["cid"], ["42"])
                payload = rendition
            elif url == CDN:
                self.assertEqual(allowed, public_video.BILI_CDN)
                fetched.append(url)
                return Response(data, url)
            else:
                self.fail("unexpected fixture URL " + url)
            return Response(json.dumps({"code": 0, "data": payload}).encode(), url)

        with mock.patch.object(public_video, "open_url", side_effect=open_fixture):
            part = public_video.bili_part(short)
            self.assertEqual(part, (BVID, 2))
            self.assertEqual(parse_qs(urlsplit(public_video.bili_player(part)).query)["p"], ["2"])
            self.assertIsNone(public_video.bili_part(WORK + "?p=1&p=2"))
            self.assertIsNone(public_video.save_bili((BVID, 3), self.root, lambda: False))
            saved = public_video.save_bili(part, self.root, lambda: False)
            self.assertEqual(saved.read_bytes(), data)
            saved.unlink()
            rendition["is_preview"] = 1
            self.assertIsNone(public_video.save_bili(part, self.root, lambda: False))
            rendition["is_preview"] = 0
            rendition["durl"][0]["length"] = 12000
            self.assertIsNone(public_video.save_bili(part, self.root, lambda: False))
            rendition["durl"][0].update(length=60000, size=len(data) + 5)
            with self.assertRaises(ValueError):
                public_video.save_bili(part, self.root, lambda: False)
            self.assertFalse(saved.exists())
            self.assertEqual(fetched, [CDN, CDN])


if __name__ == "__main__":
    unittest.main()
