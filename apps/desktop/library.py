"""Windows 收藏库的同步落库和分享解析，所有解析均在本机完成。"""

import re
import sqlite3
import stat
import unicodedata
import uuid
from contextlib import contextmanager
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from . import nas_numbers


SCHEMA = Path(__file__).resolve().parents[2] / "db" / "library" / "schema.sql"
NAS_FOLDER = "NAS同步"
NAS_MOBILE_FOLDER = "手机播放"
NAS_PREFIX = "nas/"
INVALID_NAS_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
HOSTS = {
    "bilibili": {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"},
    "douyin": {"douyin.com", "www.douyin.com", "v.douyin.com", "www.iesdouyin.com"},
    "xiaohongshu": {"xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com",
                    "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"},
}
URL = re.compile(r"""https?://[^\s<>"'【】《》「」。，！？、；]+""", re.I)
UNTITLED = "未命名视频"
SHARE_PLATFORM_SUFFIX = re.compile(r"\s*[-—–|｜]\s*(?:哔哩哔哩(?:弹幕视频网)?(?:[（(]bilibili[)）])?|bilibili|小红书)\s*$", re.I)
DOUYIN_SHARE_PREFIX = re.compile(
    r"^\s*(?:\d+\.\d+\s+)?(?:点击)?复制(?:链接)?(?:后)?\s*打开[【「]?抖音[】」]?"
    r"(?:\s*App)?\s*[，,。！!]?\s*(?:看一看|看看|查看)?\s*[：:]?\s*", re.I)
DOUYIN_SHARE_AUTHOR = re.compile(r"^[【「][^】」]{1,160}?(?:的作品|的视频|的笔记)[】」]\s*")
DOUYIN_SHARE_CODE = re.compile(r"(?:^|\s)(?:\d{1,2}/\d{1,2}\s+)?[A-Za-z][A-Za-z0-9]{1,11}:/\s*(?=\s|:|\d|[A-Za-z]|$)")
XHS_SHARE_FOOTER = re.compile(
    r"\s*(?:复制(?:后|此链接|本条信息|链接|这段文字)?\s*[，,、]?\s*)?"
    r"(?:请)?(?:打开[【「]?小红书[】」]?(?:\s*App)?\s*(?:查看|阅读)(?:这篇)?(?:笔记|作品|(?:精彩|完整)?内容|详情|原文)"
    r"|前往[【「]?小红书[】」]?\s*[，,]\s*好内容不容错过)[。！!\s]*$", re.I)
PERCENT_ENCODED = re.compile(r"(?:%[0-9a-f]{2}){2,}", re.I)
HIDDEN_TITLE_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\ufffd]")
BVIDEO = re.compile(r"/video/(BV[A-Za-z0-9]{10})/?")
SAFE_TRACKING = {"spm_id_from", "vd_source", "share_source", "share_medium", "share_plat",
                 "share_session_id", "share_tag", "timestamp", "unique_k", "up_id",
                 "bbid", "ts", "share_from", "share_times", "from_spmid", "spmid"}


def recognized_url(value):
    if not value or any(ord(c) < 32 or c == "\\" for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.username is not None or parts.port not in (None, 443):
            return None
        for platform, hosts in HOSTS.items():
            if parts.hostname in hosts:
                return platform, parts
    except ValueError:
        return None
    return None


def bilibili_params(parts):
    match = BVIDEO.fullmatch(parts.path)
    if not match or parts.hostname not in {"www.bilibili.com", "m.bilibili.com", "bilibili.com"}:
        return None
    query = parse_qs(parts.query, keep_blank_values=True)
    if parts.fragment or set(query) - SAFE_TRACKING - {"p", "t"}:
        return None
    selection = {"bvid": match.group(1)}
    for key in ("p", "t"):
        if key not in query:
            continue
        values = query[key]
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,10}", values[0]):
            return None
        value = int(values[0])
        if key == "p" and value < 1:
            return None
        selection[key] = value
    return selection


def _decode_title_fragment(match):
    try:
        return unquote(match.group(), errors="strict")
    except UnicodeDecodeError:
        return " "


def _clean_title(value, from_share=False):
    if not value:
        return ""
    text = URL.sub(" ", unescape(value))
    text = URL.sub(" ", PERCENT_ENCODED.sub(_decode_title_fragment, text))
    text = HIDDEN_TITLE_CHARS.sub("", text)
    text, douyin = DOUYIN_SHARE_PREFIX.subn("", text, count=1)
    if douyin:
        text = DOUYIN_SHARE_AUTHOR.sub("", text, count=1)
        code = DOUYIN_SHARE_CODE.search(text)
        if code:
            text = text[:code.start()]
        topic = re.fullmatch(r"\s*[#＃]\s*([\w-]+)\s*", text)
        text = topic[1] if topic else re.sub(r"(?:^|\s)[#＃].*$", "", text, flags=re.S)
        text = re.sub(r"\s*(?:…+|\.{3,})\s*$", "", text)
    text = " ".join(XHS_SHARE_FOOTER.sub("", text).split())
    if from_share and text.startswith("【") and text.endswith("】"):
        text = text[1:-1].strip()
    elif from_share and text.startswith("【") and "】" not in text:
        text = text.lstrip("【").strip()
    if from_share:
        text = SHARE_PLATFORM_SUFFIX.sub("", text).strip()
    return text[:180] if any(char.isalnum() or unicodedata.category(char) == "So" for char in text) else ""


def display_title(title, raw_share_text=None):
    raw = raw_share_text or ""
    from_share = bool(URL.search(raw or title or ""))
    for value in (title, raw):
        cleaned = _clean_title(value, from_share)
        if cleaned and cleaned not in (UNTITLED, "未命名收藏"):
            return cleaned
    return UNTITLED


def describe_share(raw):
    matches = list(URL.finditer(raw))
    urls = list(dict.fromkeys(match.group().rstrip(".,;!?)]}）") for match in matches))
    original = urls[0] if len(urls) == 1 else None
    # Sharing apps also emit plain HTTP short links. Only keep an upgraded
    # target after the regular HTTPS platform allowlist accepts it.
    if original and original.lower().startswith("http://"):
        original = "https://" + original[7:]
    recognized = recognized_url(original)
    platform, parts = recognized or ("unknown", None)
    item = dict(platform=platform, content_type="unknown", original_url=original if recognized else None,
                title=display_title(None, raw),
                identity_key=None, selected_part=None, start_seconds=None)
    if platform == "bilibili":
        selection = bilibili_params(parts)
        if selection:
            part = selection.get("p", 1)
            start = selection.get("t", 0)
            item.update(content_type="video", selected_part=part, start_seconds=start,
                        identity_key="bilibili/{}/{}/{}".format(selection["bvid"], part, start))
    elif platform == "douyin" and re.fullmatch(r"/video/[0-9]+/?", parts.path):
        item["content_type"] = "video"
        if not parts.query and not parts.fragment:
            item["identity_key"] = "douyin" + parts.path.rstrip("/")
    return item


def embed_url(value):
    recognized = recognized_url(value)
    if not recognized or recognized[0] != "bilibili":
        return None
    selection = bilibili_params(recognized[1])
    if selection:
        return "https://player.bilibili.com/player.html?" + urlencode(selection)
    return None


@contextmanager
def connection(root):
    db = sqlite3.connect(str(root / "library.sqlite"), timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            yield db
    finally:
        db.close()


def initialize(root):
    root.mkdir(parents=True, exist_ok=True)
    for name in ("media", "pending"):
        (root / name).mkdir(exist_ok=True)
    with connection(root) as db:
        db.executescript(SCHEMA.read_text(encoding="utf-8-sig"))
        nas_numbers.initialize(db)
        repair_xhs_short_shares(db)


def repair_xhs_short_shares(db):
    # Older versions kept the submission text but dropped unrecognized .cn URLs.
    candidates = db.execute(
        "SELECT i.item_id,s.raw_share_text FROM active_items i JOIN submissions s USING(item_id) "
        "LEFT JOIN item_details d USING(item_id) WHERE i.platform='unknown' AND i.original_url IS NULL "
        "AND d.source_url IS NULL AND s.raw_share_text LIKE '%xhslink.cn/%' "
        "AND s.source_seq=(SELECT min(s2.source_seq) FROM submissions s2 WHERE s2.item_id=i.item_id)"
    ).fetchall()
    for row in candidates:
        parsed = describe_share(row["raw_share_text"])
        url = parsed["original_url"]
        if parsed["platform"] != "xiaohongshu" or urlsplit(url).hostname not in {"xhslink.cn", "www.xhslink.cn"}:
            continue
        updated = db.execute("UPDATE items SET platform=?,original_url=? WHERE item_id=? "
                             "AND platform='unknown' AND original_url IS NULL",
                             (parsed["platform"], url, row["item_id"]))
        if updated.rowcount:
            db.execute("UPDATE jobs SET state='pending',available_at=0,last_error=NULL "
                       "WHERE item_id=? AND request_key='background-record/'||item_id AND kind='record' "
                       "AND state='needs_action' AND last_error=? AND item_id IN "
                       "(SELECT item_id FROM active_items WHERE content_type<>'image_text')",
                       (row["item_id"], "请在收藏详情补充这条作品的完整链接。"))


def cursor(root):
    with connection(root) as db:
        return db.execute("SELECT last_seq FROM sync_state WHERE singleton=1").fetchone()[0]


def save_page(root, previous, records):
    if not isinstance(records, list):
        raise ValueError("收件箱返回的数据格式无效")
    last = previous
    with connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT last_seq FROM sync_state WHERE singleton=1").fetchone()[0] != previous:
            raise ValueError("同步游标已变更，请重试")
        for record in records:
            seq = record["seq"]
            if type(seq) is not int or seq <= last:
                raise ValueError("收件顺序无效")
            share = record["raw_share_text"]
            identifier = record["submission_id"]
            received = record["received_at"]
            if not isinstance(share, str) or not share.strip() or len(share.encode("utf-8")) > 131072:
                raise ValueError("分享文案无效")
            if not isinstance(identifier, str) or str(uuid.UUID(identifier)) != identifier or type(received) is not int:
                raise ValueError("收件回执无效")
            values = describe_share(share)
            item = db.execute("SELECT item_id FROM items WHERE identity_key=?", (values["identity_key"],)).fetchone()
            if item is None:
                values["created_at"] = received
                item_id = db.execute(
                    "INSERT INTO items(platform,content_type,original_url,title,identity_key,selected_part,start_seconds,created_at) "
                    "VALUES(:platform,:content_type,:original_url,:title,:identity_key,:selected_part,:start_seconds,:created_at)",
                    values).lastrowid
            else:
                item_id = item["item_id"]
            db.execute("INSERT INTO submissions(submission_id,source_seq,item_id,raw_share_text,received_at) VALUES(?,?,?,?,?)",
                       (identifier, seq, item_id, share, received))
            last = seq
        db.execute("UPDATE sync_state SET last_seq=? WHERE singleton=1", (last,))
    return last


def media_path(root, relative):
    if relative.startswith(NAS_PREFIX):
        name = relative[len(NAS_PREFIX):]
        folder = root.parent / NAS_FOLDER
        if name.startswith(NAS_MOBILE_FOLDER + "/"):
            folder = folder / NAS_MOBILE_FOLDER
            name = name[len(NAS_MOBILE_FOLDER) + 1:]
        if not name or name.endswith((".", " ")) or INVALID_NAS_FILENAME.search(name):
            raise ValueError("NAS 视频文件名无效")
        target = folder / name
        # A managed file can be missing, but its directory and any existing
        # file must be physical paths on this machine.
        for path in (folder, *folder.parents):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or is_link(info):
                raise ValueError("NAS 同步目录路径无效")
        try:
            info = target.lstat()
        except FileNotFoundError:
            return target
        if not stat.S_ISREG(info.st_mode) or is_link(info):
            raise ValueError("NAS 视频文件路径无效")
        return target
    base = (root / "media").resolve()
    path = (base / relative).resolve()
    if base not in path.parents:
        raise ValueError("媒体路径无效")
    return path


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def list_items(root):
    with connection(root) as db:
        db.execute("BEGIN")  # Read the visible items and their files from the same snapshot.
        rows = db.execute(
            "SELECT i.*, d.source_url, (SELECT raw_share_text FROM submissions WHERE item_id=i.item_id ORDER BY source_seq LIMIT 1) "
            "AS raw_share_text FROM active_items i LEFT JOIN item_details d ON d.item_id=i.item_id ORDER BY i.created_at, i.item_id").fetchall()
        files = db.execute("SELECT m.* FROM media_files m JOIN active_items i ON i.item_id=m.item_id "
                           "ORDER BY m.media_id").fetchall()
        nas_labels = nas_numbers.saved(db)
    items = {}
    for row in rows:
        item = dict(row)
        item["title"] = display_title(item["title"], item["raw_share_text"])
        item["embed_url"] = embed_url(item["source_url"] or item["original_url"])
        item["media"] = []
        items[item["item_id"]] = item
    for row in files:
        media = dict(row)
        if media["media_id"] in nas_labels:
            media["nas_number"] = nas_labels[media["media_id"]]
        try:
            media["available"] = media_path(root, media["relative_path"]).is_file()
        except (ValueError, OSError):
            media["available"] = False
        media["play_url"] = "/api/media/{}".format(media["media_id"])
        items[media["item_id"]]["media"].append(media)
    return list(items.values())


def delete_item(root, item_id):
    with connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        mark_deleted(db, item_id)


def mark_deleted(db, item_id):
    if not db.execute("SELECT 1 FROM items WHERE item_id=?", (item_id,)).fetchone():
        raise KeyError("收藏不存在")
    db.execute("INSERT OR IGNORE INTO deleted_items(item_id) VALUES(?)", (item_id,))
    # A new, intentional share of the same work can then create a fresh visible item.
    db.execute("UPDATE items SET identity_key=NULL WHERE item_id=?", (item_id,))
    db.execute("UPDATE jobs SET state='cancelled',lease_token=NULL,lease_expires_at=NULL "
               "WHERE item_id=? AND state IN ('pending','running','retry','needs_action')", (item_id,))


def update_watch(root, item_id, data):
    state = data.get("watch_state")
    position = data.get("last_position_seconds")
    if state not in ("unwatched", "watching", "watched"):
        raise ValueError("观看状态无效")
    if position is not None and (type(position) is not int or not 0 <= position <= 2**31-1):
        raise ValueError("观看进度无效")
    with connection(root) as db:
        if "last_position_seconds" in data:
            changed = db.execute("UPDATE items SET watch_state=?,last_position_seconds=? "
                                 "WHERE item_id=? AND item_id NOT IN (SELECT item_id FROM deleted_items)",
                                 (state, position, item_id))
        else:
            changed = db.execute("UPDATE items SET watch_state=? "
                                 "WHERE item_id=? AND item_id NOT IN (SELECT item_id FROM deleted_items)", (state, item_id))
        if not changed.rowcount:
            raise KeyError("收藏不存在")


def update_details(root, item_id, data):
    content_type = data.get("content_type")
    if content_type not in ("video", "image_text", "unknown"):
        raise ValueError("请选择视频、图文或未知")
    value = data.get("source_url", "")
    if not isinstance(value, str) or len(value) > 16384:
        raise ValueError("作品网址无效")
    value = value.strip()
    with connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT platform, identity_key FROM active_items WHERE item_id=?", (item_id,)).fetchone()
        if not current:
            raise KeyError("收藏不存在")
        if value:
            platform, parts = recognized_url(value) or (None, None)
            patterns = {"douyin": r"/(?:share/)?(?:video|note)/[0-9]+/?",
                        "bilibili": r"/(?:video/(?:BV[A-Za-z0-9]{10}|av[0-9]+)|bangumi/play/(?:ep|ss)[0-9]+)/?",
                        "xiaohongshu": r"/(?:explore|discovery/item)/[0-9a-fA-F]{16,32}/?"}
            if not platform or not re.fullmatch(patterns[platform], parts.path) or parts.hostname in {
                    "v.douyin.com", "b23.tv", "xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"}:
                raise ValueError("请粘贴受支持平台的完整作品网址")
            if current["platform"] not in ("unknown", platform):
                raise ValueError("补充的网址与原平台不一致")
            details = describe_share(value)
            identity = details["identity_key"]
            if current["identity_key"] and identity != current["identity_key"]:
                raise ValueError("补充的网址与已识别作品或分集不一致")
            same = db.execute("SELECT item_id FROM items WHERE identity_key=?", (identity,)).fetchone()
            if same and same["item_id"] != item_id:
                identity = None  # 手动补充定位时保留两个已有收藏及各自观看记录。
            db.execute("INSERT INTO item_details(item_id,source_url) VALUES(?,?) "
                       "ON CONFLICT(item_id) DO UPDATE SET source_url=excluded.source_url", (item_id, value))
            db.execute("UPDATE items SET platform=?,original_url=COALESCE(original_url,?),"
                       "identity_key=COALESCE(identity_key,?),selected_part=?,start_seconds=? WHERE item_id=?",
                       (platform, value, identity, details["selected_part"], details["start_seconds"], item_id))
        db.execute("UPDATE items SET content_type=? WHERE item_id=?", (content_type, item_id))
