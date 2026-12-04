"""Use media explicitly published for the requested public note or video."""

import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

from . import public_video


DOUYIN = ("douyin.com", "iesdouyin.com")
DOUYIN_CDN = ("douyinvod.com", "douyinpic.com", "douyincdn.com")
XHS = ("xiaohongshu.com", "xhslink.com", "xhslink.cn")
XHS_CDN = ("xhscdn.com",)
PAGE_LIMIT = 4 * 1024 * 1024
DOUYIN_PATH = re.compile(r"/(?:share/)?video/([1-9][0-9]{4,23})/?")
XHS_PATH = re.compile(r"/(?:explore|discovery/item)/([0-9a-f]{16,32})/?", re.I)
_UNAVAILABLE = object()


class XhsPublicLoginPage(ValueError):
    """The unsigned share request reached the official account page."""


def xhs_login_page(url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname in ("xiaohongshu.com", "www.xiaohongshu.com")
            and parts.username is None and parts.port in (None, 443)
            and parts.path.rstrip("/") in ("/login", "/web/login", "/passport/login"))


class PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.canonical = ""
        self.iframe = ""

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "meta":
            key = values.get("property") or values.get("name") or ""
            if values.get("content"):
                self.meta.setdefault(key.lower(), []).append(values["content"])
        elif tag == "link" and "canonical" in (values.get("rel") or "").lower().split():
            self.canonical = values.get("href") or ""
        elif tag == "iframe":
            self.iframe = values.get("src") or ""


def _identity(url, platform):
    parsed = urlsplit(url)
    hosts = (("www.douyin.com", "m.douyin.com", "douyin.com", "www.iesdouyin.com") if platform == "douyin"
             else ("www.xiaohongshu.com", "xiaohongshu.com"))
    if parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username is not None or parsed.port not in (None, 443):
        return None
    match = (DOUYIN_PATH if platform == "douyin" else XHS_PATH).fullmatch(parsed.path)
    return match.group(1).lower() if match else None


def player_url(url):
    """Return the official public iframe for a Douyin work when it permits embedding."""
    work_id = _identity(url, "douyin")
    if not work_id:
        if urlsplit(url).hostname != "v.douyin.com":
            return None
        with public_video.open_url(url, DOUYIN) as page:
            work_id = _identity(page.geturl(), "douyin")
        if not work_id:
            return None
    endpoint = "https://open.douyin.com/api/douyin/v1/video/get_iframe_by_video?video_id=" + work_id
    with public_video.open_url(endpoint, ("open.douyin.com",)) as response:
        try:
            result = json.loads(response.read(64 * 1024))
        except (ValueError, UnicodeError):
            return None
    if not isinstance(result, dict) or result.get("err_no") != 0 or not isinstance(result.get("data"), dict):
        return None
    html = result["data"].get("iframe_code")
    if not isinstance(html, str):
        return None
    meta = PageMetadata()
    meta.feed(html)
    player = urlsplit(meta.iframe)
    if (player.scheme == "https" and player.netloc == "open.douyin.com" and player.path == "/player/video"
            and parse_qs(player.query).get("vid") == [work_id]):
        return "https://open.douyin.com/player/video?vid=" + work_id + "&autoplay=1"
    return None


def _xhs_note_detail(source, work_id):
    # The initial state can contain unrelated recommended notes. Read only the
    # requested note's keyed detail record; never recurse through a page for URLs.
    marker = re.search(r"(?:window\.)?__INITIAL_STATE__\s*=\s*(?=\{)", source)
    if not marker:
        return None
    raw = source[marker.end():].split("</script", 1)[0]
    # Some scripts serialize unavailable fields as the JavaScript literal undefined.
    raw = re.sub(r'("(?:\\.|[^"\\])*")|\bundefined\b', lambda m: m.group(1) or "null", raw)
    try:
        state = json.JSONDecoder().raw_decode(raw)[0]
        note = state["note"]["noteDetailMap"][work_id]["note"]
        if (note.get("noteId") or note.get("id") or "").lower() != work_id:
            return _UNAVAILABLE
        return note
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _xhs_note_media(source, work_id):
    note = _xhs_note_detail(source, work_id)
    if not note or note is _UNAVAILABLE:
        return note
    if note.get("type") != "video":
        return _UNAVAILABLE
    try:
        video = note["video"]
        if any(record.get(key) for record in (note, video) for key in ("drm", "isTrial", "isPreview")):
            return _UNAVAILABLE
        streams = video["media"]["stream"]
        for entry in streams.get("h264") or []:
            if not isinstance(entry, dict) or entry.get("drm") or entry.get("isPreview") or entry.get("isTrial"):
                continue
            url = entry.get("masterUrl")
            if isinstance(url, str) and url:
                return url
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def _metadata_media(source, page_url, platform, work_id):
    page = PageMetadata()
    page.feed(source)
    advertised = page.meta.get("og:url", []) + ([page.canonical] if page.canonical else [])
    if any(_identity(urljoin(page_url, address), platform) != work_id for address in advertised):
        return None
    if platform == "xiaohongshu":
        note = _xhs_note_media(source, work_id)
        if note is _UNAVAILABLE:
            return None
        if note:
            return note
    kinds = page.meta.get("og:type", [])
    if kinds and not any(kind.lower().startswith("video") for kind in kinds):
        return None
    # A video's own Open Graph media is scoped to its canonical work page.
    for key in ("og:video:secure_url", "og:video:url", "og:video"):
        urls = set(page.meta.get(key, []))
        if len(urls) == 1:
            address = urls.pop()
            if urlsplit(address).scheme == "https":
                return address
    return None


def try_save(job, url, workdir, cancelled):
    platform = job.get("platform")
    if platform not in ("douyin", "xiaohongshu"):
        return None
    if cancelled():
        raise InterruptedError("录制任务已取消")
    hosts, cdns = (DOUYIN, DOUYIN_CDN) if platform == "douyin" else (XHS, XHS_CDN)
    shared_id = _identity(url, platform)
    with public_video.open_url(url, hosts) as response:
        page_url = response.geturl()
        if platform == "xiaohongshu" and xhs_login_page(page_url):
            raise XhsPublicLoginPage("小红书将未登录的访问转到了登录页")
        work_id = _identity(page_url, platform)
        if not work_id or (shared_id and shared_id != work_id):
            return None
        raw = response.read(PAGE_LIMIT + 1)
    if len(raw) > PAGE_LIMIT:
        return None
    address = _metadata_media(raw.decode("utf-8", errors="replace"), page_url, platform, work_id)
    if not address:
        return None
    try:
        return public_video.save_mp4(address, cdns, workdir / "original.mp4", cancelled,
                                     referer="https://" + urlsplit(page_url).netloc + "/")
    except ValueError:
        # Open Graph may refer to another HTML player or a rendition without audio.
        return None
