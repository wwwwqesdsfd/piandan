"""Delete registered files after a collection's deletion has been recorded."""

import re
import sqlite3
import time
from pathlib import Path, PureWindowsPath
from threading import Event, Lock, Thread

from . import library, media, nas_sync


TABLE = """
CREATE TABLE IF NOT EXISTS media_deletions (
    media_id INTEGER NOT NULL REFERENCES media_files(media_id),
    relative_path TEXT COLLATE NOCASE NOT NULL,
    byte_size INTEGER NOT NULL,
    sha256 TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','done','protected')),
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(media_id,relative_path)
)
"""
HASH = re.compile(r"[a-f0-9]{64}")


def _has_deliveries(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nas_deliveries'").fetchone()


def _tracked_files(db, item_id):
    rows = db.execute(
        "SELECT m.media_id,m.relative_path,m.byte_size,j.request_key FROM media_files m "
        "LEFT JOIN jobs j ON j.job_id=m.job_id WHERE m.item_id=?", (item_id,)).fetchall()
    has_deliveries = _has_deliveries(db)
    for row in rows:
        media_id, relative, length, key = row
        match = nas_sync.IMPORT_KEY.fullmatch(key or "")
        checksum = match[1] if match and int(match[2]) == length else None
        delivery = None
        if has_deliveries:
            delivery = db.execute("SELECT filename,sha256 FROM nas_deliveries WHERE media_id=?", (media_id,)).fetchone()
        if delivery and HASH.fullmatch(delivery["sha256"] or ""):
            alias = library.NAS_PREFIX + delivery["filename"]
            if alias.casefold() == relative.casefold():
                checksum = checksum or delivery["sha256"]
            else:
                # A hash can also precede publication if the last write was interrupted.
                yield media_id, alias, length, delivery["sha256"]
        yield media_id, relative, length, checksum


def _target_path(root, relative):
    parts = relative.split("/")
    if (not all(part and not part.endswith((".", " ")) and not nas_sync.INVALID_COMPONENT.search(part)
                and not PureWindowsPath(part).is_reserved() for part in parts)
            or Path(parts[-1]).suffix.lower() not in media.FORMATS):
        raise ValueError("删除目标文件名无效")
    if relative.startswith(library.NAS_PREFIX):
        return library.media_path(root, relative)
    target = (root / "media").joinpath(*parts)
    nas_sync.plain_directory(target.parent)
    return target


def _still_referenced(db, media_id, relative):
    if db.execute("SELECT 1 FROM media_files WHERE relative_path=? AND media_id<>?", (relative, media_id)).fetchone():
        return True
    if relative.startswith(library.NAS_PREFIX) and _has_deliveries(db):
        name = relative[len(library.NAS_PREFIX):]
        return bool(db.execute("SELECT 1 FROM nas_deliveries WHERE filename=? COLLATE NOCASE AND media_id<>?",
                               (name, media_id)).fetchone())
    return False


class MediaDeletion:
    def __init__(self, root):
        self.root = Path(root)
        self.stop = Event()
        self.wake = Event()
        self.run_lock = Lock()
        self.thread = None
        with library.connection(self.root) as db:
            db.execute(TABLE)

    def start(self):
        self.thread = Thread(target=self._loop, name="media-deletion", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def delete_item(self, item_id):
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM active_items WHERE item_id=?", (item_id,)).fetchone():
                db.executemany("INSERT OR IGNORE INTO media_deletions(media_id,relative_path,byte_size,sha256) "
                               "VALUES(?,?,?,?)", _tracked_files(db, item_id))
            # Commit the request and stop any publisher before touching the disk.
            library.mark_deleted(db, item_id)
        while self.run_one(item_id):
            pass
        self.wake.set()
        with library.connection(self.root) as db:
            counts = dict(db.execute(
                "SELECT d.state,count(*) FROM media_deletions d JOIN media_files m USING(media_id) "
                "WHERE m.item_id=? GROUP BY d.state", (item_id,)))
        return {state: counts.get(state, 0) for state in ("pending", "protected")}

    def _loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if self.run_one():
                    continue
            except (OSError, sqlite3.Error):
                pass
            self.wake.wait(5)

    def _remove(self, row):
        relative = row["relative_path"]
        try:
            target = _target_path(self.root, relative)
            info = target.lstat()
        except FileNotFoundError:
            return
        if not row["sha256"]:
            raise ValueError("没有可校验的文件记录")
        expected = nas_sync.stamp(info)
        nas_sync.verify(target, row["byte_size"], row["sha256"])
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if _still_referenced(db, row["media_id"], relative):
                raise ValueError("该文件也被其他收藏引用")
            try:
                if _target_path(self.root, relative) != target or nas_sync.stamp(target.lstat()) != expected:
                    raise ValueError("待删除文件发生变化")
                target.unlink()
            except FileNotFoundError:
                pass

    def run_one(self, item_id=None):
        if self.stop.is_set() or not self.run_lock.acquire(blocking=False):
            return False
        try:
            with library.connection(self.root) as db:
                row = db.execute(
                    "SELECT d.* FROM media_deletions d JOIN media_files m USING(media_id) "
                    "JOIN deleted_items i ON i.item_id=m.item_id WHERE d.state='pending' AND d.retry_at<=? "
                    "AND (? IS NULL OR m.item_id=?) ORDER BY d.retry_at,d.media_id LIMIT 1",
                    (int(time.time()), item_id, item_id)).fetchone()
            if row is None:
                return False
            state, retry_at = "done", 0
            try:
                self._remove(row)
            except ValueError:
                state = "protected"  # The path or content cannot be confirmed as the original.
            except OSError:
                state = "pending"
                retry_at = int(time.time()) + min(300, 5 * 2**min(row["attempts"], 6))
            with library.connection(self.root) as db:
                db.execute("UPDATE media_deletions SET state=?,retry_at=?,attempts=attempts+1 "
                           "WHERE media_id=? AND relative_path=?", (state, retry_at, row["media_id"], row["relative_path"]))
            return True
        finally:
            self.run_lock.release()
