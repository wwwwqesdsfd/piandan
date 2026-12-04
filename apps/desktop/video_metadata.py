"""Read the displayed author and cover of the requested public work."""

import re
from html import unescape
from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from . import library, public_social, public_video


MAX_COVER_BYTES = 1024 * 1024
COVER_HOSTS = {
    "bilibili": ("hdslb.com", "biliimg.com"),
    "douyin": ("douyinpic.com", "douyincdn.com", "byteimg.com"),
    "xiaohongshu": ("xhscdn.com", "xhsimg.com"),
}
SOCIAL_HOSTS = {"douyin": public_social.DOUYIN, "xiaohongshu": public_social.XHS}
UNAVAILABLE_CODES = (400, 401, 403, 404, 410, 451)
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def _author(value):
    if not isinstance(value, str):
        return None
    text = " ".join(library.HIDDEN_TITLE_CHARS.sub("", unescape(value)).split())
    return text[:120] if text and not library.URL.search(text) else None


def share_author(raw_share_text):
    if not isinstance(raw_share_text, str):
        return None
    plain = library.HIDDEN_TITLE_CHARS.sub("", unescape(raw_share_text))
    wrapper = library.DOUYIN_SHARE_PREFIX.match(plain)
    if not wrapper:
        return None
    name = re.match(r"[【「]([^】」]{1,160}?)(?:的作品|的视频|的笔记)[】」]", plain[wrapper.end():])
    return _author(name[1]) if name else None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _image_address(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("urlDefault") or value.get("url") or value.get("urlPre")
    return None


def _image_kind(content):
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 16 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _read_cover(value, platform, page_url):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        address = urljoin(page_url, value.strip())
        if address.startswith("http://"):
            address = "https://" + address[7:]
        headers = {"Referer": "https://" + urlsplit(page_url).netloc + "/",
                   "Accept": "image/webp,image/png,image/jpeg,image/gif"}
        with public_video.open_url(address, COVER_HOSTS[platform], headers, timeout=6) as response:
            declared = response.headers.get_content_type()
            if declared not in IMAGE_TYPES and declared not in ("application/octet-stream", "binary/octet-stream"):
                return None
            size = response.headers.get("Content-Length", "")
            if size.isdecimal() and int(size) > MAX_COVER_BYTES:
                return None
            content = response.read(MAX_COVER_BYTES + 1)
    except HTTPError as exc:
        if exc.code not in UNAVAILABLE_CODES:
            raise
        return None
    except ValueError:
        return None
    found = _image_kind(content)
    if found and len(content) <= MAX_COVER_BYTES and (declared not in IMAGE_TYPES or declared == found):
        return found, content
    return None


def _public_bili(url):
    selection = public_video.bili_part(url)
    if selection is None:
        return None, None, url
    work_id, part = selection
    view = _mapping(public_video._bili_api("web-interface/view", bvid=work_id))
    if view.get("bvid") != work_id:
        return None, None, url
    owner = _mapping(view.get("owner"))
    pages = view.get("pages")
    selected = next((page for page in pages if isinstance(page, dict) and page.get("page") == part), {}) \
        if isinstance(pages, list) else {}
    if part > 1 and not selected:
        return None, None, url
    picture = (selected.get("first_frame") if part > 1 else None) or view.get("pic")
    return _author(owner.get("name")), picture, "https://www.bilibili.com/video/" + work_id


def _one(meta, key):
    values = set(meta.get(key, ()))
    return values.pop() if len(values) == 1 else None


def _xhs_information(source, work_id):
    note = public_social._xhs_note_detail(source, work_id)
    if note is public_social._UNAVAILABLE:
        return note, None
    user = _mapping(_mapping(note).get("user"))
    video = _mapping(_mapping(note).get("video"))
    images = _mapping(note).get("imageList")
    cover = _image_address(video.get("cover"))
    if not cover and isinstance(images, list) and images:
        cover = _image_address(images[0])
    return _author(user.get("nickname") or user.get("nickName")), cover


def _public_social(platform, url):
    original_id = public_social._identity(url, platform)
    with public_video.open_url(url, SOCIAL_HOSTS[platform], timeout=6) as response:
        page_url = response.geturl()
        work_id = public_social._identity(page_url, platform)
        if not work_id or (original_id and work_id != original_id):
            return None, None, url
        content = response.read(public_social.PAGE_LIMIT + 1)
    if len(content) > public_social.PAGE_LIMIT:
        return None, None, url
    source = content.decode("utf-8", errors="replace")
    page = public_social.PageMetadata()
    page.feed(source)
    advertised = page.meta.get("og:url", []) + ([page.canonical] if page.canonical else [])
    if any(public_social._identity(urljoin(page_url, value), platform) != work_id for value in advertised):
        return None, None, url
    author, cover = _xhs_information(source, work_id) if platform == "xiaohongshu" else (None, None)
    if author is public_social._UNAVAILABLE:
        return None, None, url
    author = author or _author(_one(page.meta, "author"))
    cover = cover or _one(page.meta, "og:image:secure_url") or _one(page.meta, "og:image")
    return author, cover, page_url


def lookup(platform, url, raw_share_text=None, *, cancelled=lambda: False):
    """Return `(author, (mime, bytes))`, with unavailable fields set to None."""
    shared = share_author(raw_share_text) if platform == "douyin" else None
    if not url or platform not in COVER_HOSTS or cancelled():
        return shared, None
    try:
        if platform == "bilibili":
            author, cover_url, page_url = _public_bili(url)
        else:
            author, cover_url, page_url = _public_social(platform, url)
    except HTTPError as exc:
        if exc.code not in UNAVAILABLE_CODES:
            raise
        return shared, None
    except (ValueError, TypeError):
        return shared, None
    try:
        cover = None if cancelled() else _read_cover(cover_url, platform, page_url)
    except IncompleteRead:
        cover = None
    return author or shared, cover
