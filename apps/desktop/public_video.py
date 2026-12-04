"""Save a complete public player rendition when both tracks are already in one MP4."""

import json
import os
import re
import struct
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies

from . import media


BILI = ("bilibili.com", "b23.tv")
BILI_CDN = ("bilivideo.com", "bilivideo.cn", "biliapi.net", "bilivideo.id")
AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/132.0.0.0 Safari/537.36"


def _check_url(url, suffixes):
    if not isinstance(url, str) or len(url) > 16384 or any(ord(c) < 33 or c == "\\" for c in url):
        raise ValueError("播放地址无效")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.username is not None or parts.port not in (443, None)
            or not any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)):
        raise ValueError("播放地址超出作品来源")


def open_url(url, allowed_suffixes, headers=None, timeout=12):
    _check_url(url, allowed_suffixes)

    class Redirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, newurl):
            _check_url(newurl, allowed_suffixes)
            return super().redirect_request(req, fp, code, msg, response_headers, newurl)

    options = {"User-Agent": AGENT, "Accept-Encoding": "identity"}
    options.update(headers or {})
    handlers = [Redirect()]
    proxies = getproxies()
    if os.name == "nt" and not (proxies.get("https") or proxies.get("http")):
        # A lone NO_PROXY variable otherwise hides the Windows Internet Options proxy.
        from urllib.request import getproxies_registry
        system = getproxies_registry()
        if system.get("https") or system.get("http"):
            handlers.append(ProxyHandler(system))
    return build_opener(*handlers).open(Request(url, headers=options), timeout=timeout)


def _boxes(stream, start, end):
    while start + 8 <= end:
        stream.seek(start)
        size, kind = struct.unpack(">I4s", stream.read(8))
        header = 8
        if size == 1:
            extra = stream.read(8)
            if len(extra) != 8:
                raise ValueError("媒体文件不完整")
            size = int.from_bytes(extra, "big")
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            raise ValueError("媒体文件不完整")
        yield kind, start + header, start + size
        start += size
    if start != end:
        raise ValueError("媒体文件不完整")


def check_mp4(target, duration=None):
    tracks = {}
    payload = False
    with target.open("rb") as stream:
        for kind, begin, end in _boxes(stream, 0, os.fstat(stream.fileno()).st_size):
            if kind == b"mdat" and end > begin:
                payload = True
            if kind != b"moov":
                if kind == b"pssh":
                    raise ValueError("此作品使用受保护的播放格式")
                continue
            for track, tb, te in _boxes(stream, begin, end):
                if track == b"pssh":
                    raise ValueError("此作品使用受保护的播放格式")
                if track != b"trak":
                    continue
                for atom, mb, me in _boxes(stream, tb, te):
                    if atom != b"mdia":
                        continue
                    handler, seconds = None, 0
                    for field, pos, limit in _boxes(stream, mb, me):
                        if field == b"minf":
                            for entry, left, right in _boxes(stream, pos, limit):
                                if entry != b"stbl":
                                    continue
                                for table, a, b in _boxes(stream, left, right):
                                    if table == b"stsd" and any(
                                            codec in (b"encv", b"enca") for codec, _, _ in _boxes(stream, a+8, b)):
                                        raise ValueError("此作品使用受保护的播放格式")
                        stream.seek(pos)
                        data = stream.read(min(36, limit-pos))
                        if field == b"hdlr":
                            handler = data[8:12]
                        if field == b"mdhd" and len(data) >= 20:
                            offset, width = (20, 8) if data[0] == 1 else (12, 4)
                            scale = int.from_bytes(data[offset:offset+4], "big")
                            ticks = int.from_bytes(data[offset+4:offset+4+width], "big")
                            seconds = ticks / scale if scale else 0
                    if handler and seconds > 0:
                        tracks[handler] = max(seconds, tracks.get(handler, 0))
    if not payload or not {b"vide", b"soun"} <= tracks.keys():
        raise ValueError("播放文件缺少有效的画面或音轨")
    if tracks[b"soun"] < tracks[b"vide"] - max(3, tracks[b"vide"]*0.03):
        raise ValueError("音轨时长不足，无法确认音视频完整")
    if duration and abs(tracks[b"vide"]-duration) > max(2, duration*0.015):
        raise ValueError("保存的文件与作品时长不一致")


def save_mp4(url, allowed_suffixes, target, cancelled, *, referer=None, size=None, duration=None):
    headers = {"Referer": referer} if referer else {}
    try:
        with open_url(url, allowed_suffixes, headers, timeout=20) as response, target.open("xb") as out:
            advertised = int(response.headers.get("Content-Length") or 0)
            if response.status != 200 or max(advertised, size or 0) > media.MAX_BYTES:
                raise ValueError("服务器未提供完整媒体文件")
            count = 0
            while not cancelled():
                chunk = response.read(media.CHUNK)
                if not chunk:
                    break
                count += len(chunk)
                if count > media.MAX_BYTES:
                    raise ValueError("媒体文件超过支持的大小")
                out.write(chunk)
            else:
                raise InterruptedError("录制任务已取消")
        if not count or (advertised and advertised != count) or (size and size != count):
            raise ValueError("媒体文件未接收完整")
        check_mp4(target, duration)
        return target
    except Exception:
        target.unlink(missing_ok=True)
        raise


def _bili_api(path, **params):
    with open_url("https://api.bilibili.com/x/" + path + "?" + urlencode(params), BILI,
                  {"Referer": "https://www.bilibili.com/"}) as response:
        body = json.loads(response.read(2_000_000))
    return body.get("data") if body.get("code") == 0 else None


def bili_part(url):
    parts = urlsplit(url)
    if parts.hostname == "b23.tv":
        with open_url(url, BILI) as page:
            parts = urlsplit(page.geturl())
    if parts.hostname not in ("www.bilibili.com", "bilibili.com", "m.bilibili.com"):
        return None
    work = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10})/?", parts.path)
    values = parse_qs(parts.query, keep_blank_values=True).get("p", ["1"])
    if work and len(values) == 1 and re.fullmatch(r"[1-9][0-9]{0,5}", values[0]):
        return work.group(1), int(values[0])
    return None


def bili_player(part):
    bvid, number = part
    return "https://player.bilibili.com/player.html?" + urlencode(
        {"bvid": bvid, "p": number, "autoplay": 1, "muted": 0, "danmaku": 0})


def save_bili(part, workdir, cancelled):
    bvid, number = part
    view = _bili_api("web-interface/view", bvid=bvid)
    if not view or view.get("bvid") != bvid:
        return None
    pages = view.get("pages") or []
    page = next((p for p in pages if p.get("page") == number), None)
    if not page or not page.get("duration") or cancelled():
        return None
    rendition = _bili_api("player/playurl", bvid=bvid, cid=page["cid"], qn=64, fnval=0, platform="html5")
    if not rendition or rendition.get("is_preview"):
        return None
    files = rendition.get("durl") or []
    if len(files) != 1 or not files[0].get("length") or not files[0].get("size"):
        return None
    file = files[0]
    if abs(file["length"]/1000 - page["duration"]) > max(2, page["duration"]*0.015):
        return None
    return save_mp4(file["url"], BILI_CDN, workdir / "original.mp4", cancelled,
                    referer="https://www.bilibili.com/", size=file["size"], duration=page["duration"])
