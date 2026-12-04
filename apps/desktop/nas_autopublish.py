"""Publish finished, newly collected videos through the dedicated UGREEN folder."""

import sqlite3
import time
from pathlib import Path

from . import library, nas_playback, nas_storage


PREFIX = library.NAS_PREFIX + library.NAS_MOBILE_FOLDER + "/"
SCHEMA = """
CREATE TABLE IF NOT EXISTS nas_mobile_publish_settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    after_item_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS nas_mobile_publish_jobs (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(media_id),
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);
"""
MEDIA_ROWS = """
    FROM media_files m JOIN active_items i USING(item_id)
    JOIN nas_mobile_publish_settings s ON s.singleton=1
    JOIN nas_deliveries d ON d.media_id=m.media_id AND d.delivered=1
    LEFT JOIN nas_mobile_publish_jobs j ON j.media_id=m.media_id
    WHERE m.coverage='full' AND m.relative_path GLOB ?
"""


def includes(db, item_id, new_item):
    # Older libraries can publish a receipt while the new desktop service is starting.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='nas_mobile_publish_settings'").fetchone():
        return False
    row = db.execute("SELECT after_item_id FROM nas_mobile_publish_settings WHERE singleton=1").fetchone()
    return bool(row and (new_item or (item_id is not None and item_id > row[0])))


def prepare(root):
    """Reserve the new collection boundary once, even if setting up the share takes a while."""
    from .nas_sync import plain_directory

    root = Path(root)
    folder = root.parent / library.NAS_FOLDER / library.NAS_MOBILE_FOLDER
    with library.connection(root) as db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        if not nas_storage.enabled(db, root):
            raise ValueError("请先启用绿联同步目录作为片单的主存储。")
        plain_directory(folder)
        current = db.execute("SELECT after_item_id FROM nas_mobile_publish_settings").fetchone()
        if current:
            return current[0]
        if next(folder.iterdir(), None) is not None:
            raise ValueError("首次启用时，请使用空的“手机播放”专属目录。")
        cutoff = db.execute("SELECT coalesce(max(item_id),0) FROM items").fetchone()[0]
        db.execute("INSERT INTO nas_mobile_publish_settings VALUES(1,?)", (cutoff,))
        return cutoff


def configure(root, share_url, code, expires_on=None):
    root = Path(root)
    prepare(root)
    nas_playback.configure_folder(root, library.NAS_MOBILE_FOLDER, share_url, code, expires_on)
    with library.connection(root) as db:
        db.execute("UPDATE nas_mobile_publish_jobs SET retry_at=0,last_error=''")


def status(root):
    with library.connection(root) as db:
        cutoff = db.execute("SELECT after_item_id FROM nas_mobile_publish_settings").fetchone()
        if not cutoff:
            return {"prepared": False, "enabled": False, "needs_renewal": False, "folder_share": None, "pending": 0,
                    "ready": 0, "last_error": ""}
        counts = db.execute("SELECT count(*),count(j.media_id)" + MEDIA_ROWS, (PREFIX + "*",)).fetchone()
        failed = db.execute("SELECT j.last_error" + MEDIA_ROWS + " AND j.last_error<>'' "
                            "ORDER BY j.retry_at DESC LIMIT 1", (PREFIX + "*",)).fetchone()
    enabled = nas_playback.folder_configured(root)
    share_error = nas_playback.folder_error(root) if enabled else ""
    return {"prepared": True, "enabled": enabled, "needs_renewal": bool(share_error),
            "folder_share": nas_playback.folder_share_info(root),
            "pending": counts[1], "ready": counts[0] - counts[1],
            "last_error": share_error or (failed[0] if failed else "")}


def run_one(root):
    # NasSync serializes this worker. A crash leaves the durable job for the next startup.
    with library.connection(root) as db:
        row = db.execute("SELECT j.media_id,m.relative_path,j.attempts" + MEDIA_ROWS +
                         " AND j.retry_at<=? ORDER BY j.retry_at,j.media_id LIMIT 1",
                         (PREFIX + "*", int(time.time()))).fetchone()
    if not row or not nas_playback.folder_configured(root) or nas_playback.folder_error(root):
        return False
    media_id = row["media_id"]
    try:
        name = library.media_path(root, row["relative_path"]).name
        nas_playback.bind_folder_file(root, media_id, name)
    except (nas_playback.ShareUnavailable, ValueError, OSError, KeyError, sqlite3.OperationalError):
        # The desktop delivery receipt can arrive before the uploaded file is visible on the NAS.
        delay = min(600, 15 * 2**min(row["attempts"], 6))
        with library.connection(root) as db:
            db.execute("UPDATE nas_mobile_publish_jobs SET attempts=attempts+1,retry_at=?,last_error=? "
                       "WHERE media_id=?", (int(time.time()) + delay,
                                           "等待绿联文件同步或分享恢复，片单会自动重试。", media_id))
    else:
        with library.connection(root) as db:
            db.execute("DELETE FROM nas_mobile_publish_jobs WHERE media_id=?", (media_id,))
    return True
