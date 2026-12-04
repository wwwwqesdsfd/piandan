"""Resolve single-file and dedicated mobile-folder shares through UGREEN's web UI."""

import json
import re
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.error import HTTPError
from weakref import WeakValueDictionary

from . import browser_capture, library, nas_proof
from .nas_proof import ShareUnavailable


class FolderShareExpired(ShareUnavailable):
    pass


SCHEMA = """CREATE TABLE IF NOT EXISTS nas_playback_bindings (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(media_id) ON DELETE CASCADE,
    protected_share BLOB NOT NULL)"""
FOLDER_SCHEMA = """CREATE TABLE IF NOT EXISTS nas_playback_folder (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), folder_name TEXT NOT NULL, protected_share BLOB NOT NULL,
    last_error TEXT NOT NULL DEFAULT '')"""
EXPIRY_SCHEMA = """CREATE TABLE IF NOT EXISTS nas_playback_folder_expiry (
    singleton INTEGER PRIMARY KEY REFERENCES nas_playback_folder(singleton) ON DELETE CASCADE,
    expires_on TEXT NOT NULL, estimated INTEGER NOT NULL CHECK(estimated IN (0,1)))"""
MEMBERS_SCHEMA = """CREATE TABLE IF NOT EXISTS nas_playback_folder_files (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(media_id) ON DELETE CASCADE, filename TEXT NOT NULL)"""
_locks = WeakValueDictionary()
_locks_guard = threading.Lock()
_browser_slots = threading.BoundedSemaphore(2)
_cached = {}
DOMAINS = ("ugreen.cloud", "cloud.ugreengroup.com")


def _media_lock(root, media_id):
    key = (str(root), media_id)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def official_url(value, media=False):
    if not isinstance(value, str) or len(value) > 16384 or any(c.isspace() or c == "\\" for c in value):
        return False
    try:
        url = urlsplit(value)
        if url.scheme != "https" or url.port not in (443, None) or url.username is not None:
            return False
        if media:
            return bool(re.fullmatch(r"s[0-9]+\.ugreen\.cloud", url.hostname or "") and url.path.strip("/"))
        return url.hostname == "web.ugreen.cloud" and bool(url.path.strip("/") or url.fragment or url.query)
    except ValueError:
        return False


def _table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _folder(db):
    if _table(db, "nas_playback_folder"):
        return db.execute("SELECT folder_name,protected_share,last_error FROM nas_playback_folder WHERE singleton=1").fetchone()


def folder_configured(root):
    with library.connection(root) as db:
        return _folder(db) is not None


def folder_error(root):
    with library.connection(root) as db:
        current = _folder(db)
        return current[2] if current else ""


def folder_share_info(root):
    """Paired phones need only the date and availability of the shared folder."""
    with library.connection(root) as db:
        if not _table(db, "nas_playback_folder"):
            return None
        if _table(db, "nas_playback_folder_expiry"):
            row = db.execute("SELECT f.last_error,e.expires_on,e.estimated FROM nas_playback_folder f "
                             "LEFT JOIN nas_playback_folder_expiry e USING(singleton) WHERE f.singleton=1").fetchone()
        else:
            row = db.execute("SELECT last_error,NULL,0 FROM nas_playback_folder WHERE singleton=1").fetchone()
    if not row:
        return None
    return {"expires_on": row[1], "estimated": bool(row[2]), "needs_renewal": bool(row[0])}


def _expiry_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ValueError("请填写有效的到期日期，格式为年-月-日。")


def _label_date(label):
    match = re.search(r"(?<!\d)(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?!\d)", label)
    if match:
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            pass


def _provider_expiry(labels, observed_on):
    """Use the UGREEN share header; list rows also contain unrelated file dates."""
    expiration = labels.get("expiration") or ""
    absolute = _label_date(expiration)
    if absolute:
        return absolute.isoformat(), False
    countdown = re.search(r"(\d{1,3})\s*天后(?:失效|到期|过期)|剩余\s*(\d{1,3})\s*天", expiration)
    if countdown:
        days = int(countdown[1] or countdown[2])
        return (observed_on + timedelta(days=days)).isoformat(), True
    duration = re.search(r"有效期[：:\s]*(\d{1,3})\s*天", expiration)
    created = _label_date(labels.get("created") or "")
    if duration and created:
        return (created + timedelta(days=int(duration[1]))).isoformat(), True


def _write_expiry(db, metadata):
    db.execute(EXPIRY_SCHEMA)
    if metadata:
        db.execute("INSERT INTO nas_playback_folder_expiry(singleton,expires_on,estimated) VALUES(1,?,?) "
                   "ON CONFLICT(singleton) DO UPDATE SET expires_on=excluded.expires_on,estimated=excluded.estimated",
                   metadata)
    else:
        db.execute("DELETE FROM nas_playback_folder_expiry WHERE singleton=1")


def configure_folder(root, folder_label, share_url, code, expires_on=None):
    from .feishu import protect
    if folder_label != library.NAS_MOBILE_FOLDER:
        raise ValueError("请仅使用片单专用的手机播放文件夹。")
    _validate_share(share_url, code)
    expires_on = _expiry_date(expires_on)
    try:
        metadata = _from_page(share_url, code, None, folder_label)
    except ShareUnavailable:
        raise
    except Exception:
        raise ShareUnavailable("暂时无法从绿联验证手机播放目录，请检查网络后重试。") from None
    protected = protect(json.dumps([share_url, code]).encode("utf-8"))
    if expires_on and (not metadata or metadata[1]):
        metadata = (expires_on, False)
    with library.connection(root) as db:
        db.execute(FOLDER_SCHEMA)
        db.execute(MEMBERS_SCHEMA)
        db.execute("INSERT INTO nas_playback_folder(singleton,folder_name,protected_share) VALUES(1,?,?) "
                   "ON CONFLICT(singleton) DO UPDATE SET folder_name=excluded.folder_name,"
                   "protected_share=excluded.protected_share,last_error=''",
                   (folder_label, protected))
        _write_expiry(db, metadata)


def refresh_folder_expiry(root):
    """Read existing binding once on upgrade without replacing it or exposing its credentials."""
    with library.connection(root) as db:
        folder = _folder(db)
    if folder:
        share, code = _credentials(folder[1])
        metadata = _from_page(share, code, None, folder[0])
        if metadata:
            with library.connection(root) as db:
                db.execute("BEGIN IMMEDIATE")
                current = _folder(db)
                saved = (db.execute("SELECT estimated FROM nas_playback_folder_expiry WHERE singleton=1").fetchone()
                         if _table(db, "nas_playback_folder_expiry") else None)
                if current and current[1] == folder[1] and (not saved or saved[0] or not metadata[1]):
                    _write_expiry(db, metadata)
    return folder_share_info(root)


def bound_ids_in(db):
    bound = set()
    for table in ("nas_playback_bindings", "nas_playback_folder_files"):
        if _table(db, table):
            bound.update(row[0] for row in db.execute("SELECT media_id FROM " + table))
    return bound


def bound_ids(root):
    with library.connection(root) as db:
        return bound_ids_in(db)


def desktop_items(root, items):
    bound = bound_ids(root)
    with library.connection(root) as db:
        configured = _folder(db) is not None
        verified = ({r[0] for r in db.execute("SELECT media_id FROM nas_playback_proofs")}
                    if _table(db, "nas_playback_proofs") else set())
    for item in items:
        for file in item["media"]:
            media_id = file["media_id"]
            file["nas_bound"] = media_id in bound
            if file["nas_bound"] or (configured and (file.get("nas_number") or
                                                     file["relative_path"].startswith(library.NAS_PREFIX))):
                file["local_available"] = file["available"]
                file["playback_source"] = "nas"
                file["available"] = file["nas_bound"]
                file["play_url"] = "/api/nas-play/{}".format(media_id) if file["nas_bound"] else None
                if file["nas_bound"] and media_id not in verified:
                    file["nas_first_check"] = True
    return items


def public_items(root, items):
    bound = bound_ids(root)
    pending = set()
    with library.connection(root) as db:
        folder = _folder(db)
        if folder:
            prefix = library.NAS_PREFIX + library.NAS_MOBILE_FOLDER + "/"
            pending = {row[0] for row in db.execute(
                "SELECT media_id FROM media_files WHERE substr(relative_path,1,?)=? AND coverage='full'",
                (len(prefix), prefix))} - bound
    for item in items:
        if item["media"]:
            item["nas_unbound"] = all(file["media_id"] not in bound for file in item["media"])
            if any(file["media_id"] in pending for file in item["media"]):
                item["nas_auto_pending"] = True
                if folder[2]:
                    item["nas_share_needs_renewal"] = True
        item["media"] = [dict(file, play_url="/v1/mobile/nas-play/" + str(file["media_id"]))
                         for file in item["media"] if file["media_id"] in bound]
    return items


def _validate_share(share, code):
    if not official_url(share) or not isinstance(code, str) or not re.fullmatch("[a-zA-Z0-9]{1,16}", code):
        raise ShareUnavailable("请使用绿联的 HTTPS 分享地址和提取码。")


def _resolve(share, code, source, folder=None):
    _validate_share(share, code)
    try:
        media_url = _from_page(share, code, source.name, folder)
        if not official_url(media_url, media=True):
            raise ShareUnavailable("绿联尚未提供可用的 HTTPS 视频地址。")
        nas_proof.verify(media_url, source)
        return media_url
    except ShareUnavailable:
        raise
    except HTTPError as exc:
        if exc.code in (404, 410):
            raise ShareUnavailable("绿联分享中找不到这个文件，请确认视频仍在 NAS 的分享目录。") from None
        raise ShareUnavailable("绿联暂时无法读取视频，请稍后重试。") from None
    except Exception:
        raise ShareUnavailable("暂时无法从绿联取得视频，请稍后重试。") from None


def bind(root, media_id, share, code):
    """Called by the local operator only. Validate the selected file before committing."""
    from .feishu import protect
    with _media_lock(root, media_id):
        source = nas_proof.source(root, media_id)
        url = _resolve(share, code, source)
        secret = protect(json.dumps([share, code]).encode("utf-8"))
        with library.connection(root) as db:
            db.execute(SCHEMA)
            db.execute("INSERT INTO nas_playback_bindings VALUES(?,?) ON CONFLICT(media_id) DO UPDATE "
                       "SET protected_share=excluded.protected_share", (media_id, secret))
            nas_proof.save(db, media_id, source)
        _cached[(str(root), media_id)] = (time.monotonic(), secret, url)


def _credentials(secret):
    from .feishu import protect
    try:
        return json.loads(protect(secret, decrypt=True))
    except Exception:
        raise ShareUnavailable("请在保存分享设置的 Windows 用户下启动片单。") from None


def _resolve_folder(root, folder, source):
    if folder[2]:
        raise FolderShareExpired(folder[2])
    share, code = _credentials(folder[1])
    try:
        return _resolve(share, code, source, folder[0])
    except FolderShareExpired as exc:
        with library.connection(root) as db:
            db.execute("UPDATE nas_playback_folder SET last_error=? WHERE singleton=1 AND protected_share=?",
                       (str(exc), folder[1]))
        raise


def bind_folder_file(root, media_id, expected_name=None):
    """Publish the catalog entry only after the exact file is available on the NAS."""
    root = Path(root)
    with _media_lock(root, media_id):
        source = nas_proof.source(root, media_id)
        with library.connection(root) as db:
            folder = _folder(db)
        if not folder or source.relative != library.NAS_PREFIX + folder[0] + "/" + source.name:
            raise ShareUnavailable("这条视频尚未保存到已配置的手机播放目录。")
        if expected_name is not None and source.name != expected_name:
            raise ShareUnavailable("视频名称与手机播放目录中的目标不一致。")
        url = _resolve_folder(root, folder, source)
        with library.connection(root) as db:
            db.execute("BEGIN IMMEDIATE")
            current = _folder(db)
            if not current or tuple(current) != tuple(folder):
                raise ShareUnavailable("绿联目录分享已更新，正在等待重试。")
            db.execute("INSERT INTO nas_playback_folder_files VALUES(?,?) ON CONFLICT(media_id) "
                       "DO UPDATE SET filename=excluded.filename", (media_id, source.name))
            nas_proof.save(db, media_id, source)
        _cached[(str(root), media_id)] = (time.monotonic(), folder[1], url)


def playback(root, media_id):
    with _media_lock(root, media_id):
        return _playback(root, media_id)


def _playback(root, media_id):
    folder_name = None
    row = None
    with library.connection(root) as db:
        media = db.execute("SELECT m.relative_path FROM media_files m JOIN active_items i USING(item_id) "
                           "WHERE m.media_id=?", (media_id,)).fetchone()
        if not media:
            raise KeyError("收藏已移除")
        # A folder membership is committed only after verification against this exact media file.
        if _table(db, "nas_playback_folder_files"):
            row = db.execute("SELECT f.protected_share,f.folder_name,m.filename,f.last_error FROM nas_playback_folder f "
                             "JOIN nas_playback_folder_files m ON f.singleton=1 WHERE m.media_id=?", (media_id,)).fetchone()
            if row:
                folder_name = row[1]
        if (not row or row[3]) and _table(db, "nas_playback_bindings"):
            single = db.execute("SELECT protected_share FROM nas_playback_bindings WHERE media_id=?", (media_id,)).fetchone()
            if single:
                row, folder_name = single, None
    if not row:
        raise KeyError("这条视频尚未绑定绿联分享")
    if folder_name and row[3]:
        raise FolderShareExpired(row[3])
    if folder_name and media[0] != library.NAS_PREFIX + folder_name + "/" + row[2]:
        raise ShareUnavailable("该视频在手机播放目录中的位置已更改。")
    key = (str(root), media_id)
    cached = _cached.get(key)
    if cached and cached[1] == row[0] and time.monotonic() - cached[0] < 90:
        return cached[2]
    source = nas_proof.source(root, media_id)
    if folder_name:
        url = _resolve_folder(root, (folder_name, row[0], row[3]), source)
    else:
        share, code = _credentials(row[0])
        url = _resolve(share, code, source)
    if source.sample:
        with library.connection(root) as db:
            nas_proof.save(db, media_id, source)
    _cached[key] = (time.monotonic(), row[0], url)
    return url


def _from_page(share, code, name, folder=None):
    download = {}

    def remember_download(event):
        if event["method"] == "Browser.downloadWillBegin":
            download.update(event["params"])

    script = (Path(__file__).with_name("ugreen_share.js")).read_text(encoding="utf-8")
    with _browser_slots, browser_capture._browser(tempfile.gettempdir(), lambda: False, DOMAINS) as cdp:
        cdp.on_event = remember_download
        cdp.call("Emulation.setUserAgentOverride", {"userAgent": "Mozilla/5.0 (Linux; Android 13; Mobile) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Mobile Safari/537.36"})
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 430, "height": 860, "deviceScaleFactor": 1, "mobile": True})
        cdp.call("Browser.setDownloadBehavior", {"behavior": "deny", "eventsEnabled": True}, browser=True)
        cdp.call("Page.navigate", {"url": share})
        end = time.monotonic() + 65
        while time.monotonic() < end:
            result = cdp.call("Runtime.evaluate", {"expression": "(" + script + ")(" +
                              json.dumps(code) + "," + json.dumps(name) + "," + json.dumps(folder) + ")", "returnByValue": True,
                              "userGesture": True}).get("result", {}).get("value")
            if download:
                if download.get("suggestedFilename") != name:
                    raise ShareUnavailable("绿联分享内的文件名与所选视频不一致。")
                return download.get("url")
            if isinstance(result, dict) and official_url(result.get("url"), media=True):
                return result["url"]
            if result == "folder-verified" and folder and name is None:
                details = cdp.call("Runtime.evaluate", {"expression": """(() => {
                    const header = document.querySelector('.share-info-header');
                    const expiry = header?.querySelector('.expire');
                    return {expiration:[expiry?.title,expiry?.innerText].filter(Boolean).join(' '),
                            created:header?.querySelector('.share-time')?.innerText || ''};
                })()""", "returnByValue": True}).get("result", {}).get("value") or {}
                observed_on = datetime.now(timezone(timedelta(hours=8))).date()
                return _provider_expiry(details, observed_on)
            if result == "wrong-folder":
                raise ShareUnavailable("请分享专用的手机播放文件夹，并确认提取码。")
            if result == "pending":
                raise ShareUnavailable("绿联的「手机播放」目录中没有找到这份视频，请确认文件已同步、名称未变。")
            if result in ("expired", "rejected"):
                if folder:
                    raise FolderShareExpired("绿联目录分享已失效，请在电脑的「后台保存与同步」更新目录分享和提取码。")
                raise ShareUnavailable("绿联分享已过期或取消，请在电脑重新绑定该视频。")
            if result == "ambiguous":
                if folder:
                    raise ShareUnavailable("绿联目录中出现重名条目，暂时无法确认目标视频。")
                raise ShareUnavailable("请为这条视频使用单文件分享。")
            time.sleep(0.4)
    raise ShareUnavailable("绿联未返回视频地址，请检查提取码、分享有效期和 NAS 的连接。")
