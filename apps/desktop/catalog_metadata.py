"""Persistent author and cover cache, filled independently of browsing and playback."""

import sqlite3
import time
from functools import partial
from http.client import HTTPException
from pathlib import Path
from threading import Event, Thread

from . import library, media, video_metadata


TABLE = """
CREATE TABLE IF NOT EXISTS catalog_metadata (
    item_id INTEGER PRIMARY KEY REFERENCES items(item_id),
    source_url TEXT NOT NULL,
    media_revision INTEGER NOT NULL,
    author TEXT,
    cover_mime TEXT,
    attempts INTEGER NOT NULL,
    retry_at INTEGER,
    cover_data BLOB,
    CHECK ((cover_mime IS NULL AND cover_data IS NULL) OR
           (cover_mime IN ('image/jpeg','image/png','image/webp','image/gif') AND cover_data IS NOT NULL AND
            length(cover_data) BETWEEN 1 AND 1048576))
)
"""
SOURCE = "COALESCE(d.source_url,i.original_url,'')"
CONTEXT = " FROM active_items i LEFT JOIN item_details d ON d.item_id=i.item_id "
CURRENT_CACHE = f"JOIN catalog_metadata c ON c.item_id=i.item_id AND c.source_url={SOURCE} "
SHARE = ("CASE WHEN d.source_url IS NULL OR d.source_url=i.original_url THEN "
         "(SELECT s.raw_share_text FROM submissions s WHERE s.item_id=i.item_id "
         "ORDER BY s.source_seq LIMIT 1) END")
RETRY_DELAYS = (300, 1800, 10800, 43200, 86400, 604800)


def _has_cache(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_metadata'").fetchone()


def _share_author(platform, raw):
    return video_metadata.share_author(raw or "") if platform == "douyin" else None


def decorate_items(root, items, cover_prefix):
    """Add private, same-origin cover addresses and author names without exposing source data."""
    if not items:
        return items
    with library.connection(Path(root)) as db:
        if _has_cache(db):
            sql = (f"SELECT i.item_id,i.platform,{SHARE} AS raw_share_text,c.author,c.cover_mime"
                   f"{CONTEXT}LEFT {CURRENT_CACHE}")
        else:
            sql = (f"SELECT i.item_id,i.platform,{SHARE} AS raw_share_text,NULL AS author,NULL AS cover_mime"
                   f"{CONTEXT}")
        metadata = {row["item_id"]: row for row in db.execute(sql)}
    prefix = cover_prefix.rstrip("/") + "/"
    for item in items:
        row = metadata.get(item["item_id"])
        if row is None:
            continue
        author = row["author"] or _share_author(row["platform"], row["raw_share_text"])
        if author:
            item["author"] = author
        if row["cover_mime"]:
            item["cover_url"] = prefix + str(row["item_id"])
    return items


def cover(root, item_id):
    with library.connection(Path(root)) as db:
        if not _has_cache(db):
            return None
        row = db.execute(f"SELECT c.cover_mime,c.cover_data{CONTEXT}{CURRENT_CACHE}"
                         "WHERE i.item_id=? AND c.cover_mime IS NOT NULL", (item_id,)).fetchone()
    if row:
        return row["cover_mime"], row["cover_data"]
    return None


def _local_thumbnail(path, cancelled):
    from . import local_cover
    return local_cover.thumbnail(path, cancelled)


def _can_lookup(platform, url):
    source = library.recognized_url(url)
    return bool(source and source[0] == platform)


def _bounded_cover(result):
    if result is None:
        return None
    mime, data = result
    if mime in video_metadata.IMAGE_TYPES and isinstance(data, bytes) and 0 < len(data) <= video_metadata.MAX_COVER_BYTES:
        return result
    return None


class CatalogMetadata:
    def __init__(self, root, lookup=None, thumbnail=None):
        self.root = Path(root)
        self.stop = Event()
        self.lookup = lookup if lookup is not None else partial(video_metadata.lookup, cancelled=self.stop.is_set)
        self.thumbnail = thumbnail if thumbnail is not None else _local_thumbnail
        self.thread = None
        with library.connection(self.root) as db:
            db.execute(TABLE)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()
        self.thread = Thread(target=self._loop, name="catalog-metadata", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=3)

    def _loop(self):
        while not self.stop.is_set():
            try:
                worked = self.run_one()
            except (OSError, sqlite3.Error):
                worked = False
            self.stop.wait(1 if worked else 5)

    def _candidate(self, now):
        with library.connection(self.root) as db:
            # A just-saved media file can fill a missing cover before the next remote retry.
            rows = db.execute(f"""
                WITH eligible AS (
                    SELECT i.item_id,i.platform,i.created_at,{SOURCE} AS source_url,{SHARE} AS raw_share_text,
                           COALESCE((SELECT max(m.media_id) FROM media_files m WHERE m.item_id=i.item_id),0)
                           AS media_revision
                    {CONTEXT}
                )
                SELECT e.*,c.author,c.cover_mime,c.attempts
                FROM eligible e LEFT JOIN catalog_metadata c ON c.item_id=e.item_id AND c.source_url=e.source_url
                WHERE (e.source_url<>'' OR e.media_revision>0) AND
                      (c.item_id IS NULL OR c.retry_at<=? OR
                       (c.cover_mime IS NULL AND c.media_revision<>e.media_revision))
                ORDER BY COALESCE(c.retry_at,0),e.created_at DESC,e.item_id DESC
            """, (now,))
            for row in rows:
                if row["media_revision"] or _can_lookup(row["platform"], row["source_url"]):
                    return row
        return None

    def _cover_from_local(self, item_id):
        with library.connection(self.root) as db:
            files = db.execute(
                "SELECT m.relative_path,m.byte_size FROM media_files m JOIN active_items i ON i.item_id=m.item_id "
                "WHERE m.item_id=? ORDER BY (m.coverage='full') DESC,m.media_id DESC", (item_id,)).fetchall()
        for media_file in files:
            if self.stop.is_set():
                break
            try:
                path = library.media_path(self.root, media_file["relative_path"])
                if (path.suffix.lower() in media.FORMATS and path.is_file() and
                        path.stat().st_size == media_file["byte_size"]):
                    result = _bounded_cover(self.thumbnail(path, self.stop.is_set))
                    if result is not None:
                        return result
            except (ImportError, OSError, RuntimeError, ValueError):
                continue
        return None

    def _save(self, item, author, image, retry_at, attempts):
        mime, data = image if image else (None, None)
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(f"SELECT i.item_id{CONTEXT}WHERE i.item_id=? AND i.platform=? AND {SOURCE}=?",
                                 (item["item_id"], item["platform"], item["source_url"])).fetchone()
            if not current or self.stop.is_set():
                return
            db.execute("""
                INSERT INTO catalog_metadata(item_id,source_url,media_revision,author,cover_mime,attempts,retry_at,cover_data)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(item_id) DO UPDATE SET source_url=excluded.source_url,media_revision=excluded.media_revision,
                    author=excluded.author,
                    cover_mime=CASE WHEN catalog_metadata.source_url=excluded.source_url
                                    THEN COALESCE(excluded.cover_mime,catalog_metadata.cover_mime)
                                    ELSE excluded.cover_mime END,
                    cover_data=CASE WHEN catalog_metadata.source_url=excluded.source_url
                                    THEN COALESCE(excluded.cover_data,catalog_metadata.cover_data)
                                    ELSE excluded.cover_data END,
                    attempts=excluded.attempts,retry_at=excluded.retry_at
            """, (item["item_id"], item["source_url"], item["media_revision"], author, mime, attempts, retry_at, data))

    def run_one(self):
        if self.stop.is_set():
            return False
        item = self._candidate(int(time.time()))
        if item is None:
            return False
        author = image = None
        remote = _can_lookup(item["platform"], item["source_url"])
        if remote:
            try:
                author, image = self.lookup(item["platform"], item["source_url"], item["raw_share_text"])
                image = _bounded_cover(image)
            except (OSError, HTTPException, KeyError, TypeError, ValueError):
                pass
        if self.stop.is_set():
            return True
        if not image and not item["cover_mime"] and item["media_revision"]:
            image = self._cover_from_local(item["item_id"])
        author = author or item["author"] or _share_author(item["platform"], item["raw_share_text"])
        attempts = (item["attempts"] or 0) + 1
        needs_retry = not (image or item["cover_mime"]) or (remote and not author)
        delay = RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
        retry_at = int(time.time()) + delay if needs_retry else None
        self._save(item, author, image, retry_at, attempts)
        return True
