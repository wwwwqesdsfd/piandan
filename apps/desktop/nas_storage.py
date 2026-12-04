"""Primary media storage in the local folder watched by UGREEN."""

from pathlib import Path

from . import library, nas_numbers
from .library import NAS_PREFIX


def enabled(db, root):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nas_primary_storage'").fetchone():
        return False
    row = db.execute("SELECT s.destination FROM nas_primary_storage p JOIN nas_delivery_settings s "
                     "USING(singleton) WHERE p.singleton=1").fetchone()
    return bool(row and Path(row[0]) == root.parent / library.NAS_FOLDER)


def enable(db, root):
    row = db.execute("SELECT destination FROM nas_delivery_settings WHERE singleton=1").fetchone()
    if not row or Path(row[0]) != root.parent / library.NAS_FOLDER:
        raise ValueError("请先配置片单的 NAS 同步目录")
    library.media_path(root, NAS_PREFIX + "片单.mp4")
    db.execute("CREATE TABLE IF NOT EXISTS nas_primary_storage "
               "(singleton INTEGER PRIMARY KEY CHECK(singleton=1))")
    db.execute("CREATE TABLE IF NOT EXISTS nas_media_paths "
               "(publication_key TEXT PRIMARY KEY, relative_path TEXT COLLATE NOCASE NOT NULL UNIQUE)")
    db.execute("INSERT OR IGNORE INTO nas_primary_storage VALUES(1)")
    db.execute("UPDATE nas_delivery_settings SET after_media_id=0 WHERE singleton=1")


def reserved(db, key):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nas_media_paths'").fetchone():
        row = db.execute("SELECT relative_path FROM nas_media_paths WHERE publication_key=?", (key,)).fetchone()
        return row[0] if row else None
    return None


def reserve(db, root, key, title, ext, *, item_id=None, coverage="full", new_item=False):
    from .nas_sync import filename_for
    from . import nas_autopublish

    existing = reserved(db, key)
    if existing or not enabled(db, root):
        return existing
    serial = nas_numbers.reserve(db, key)
    name = filename_for(title, serial, "video" + ext)
    relative = NAS_PREFIX + name
    if coverage == "full" and nas_autopublish.includes(db, item_id, new_item):
        relative = nas_autopublish.PREFIX + name
    db.execute("INSERT INTO nas_media_paths VALUES(?,?)", (key, relative))
    return relative


def is_primary_path(relative):
    return relative.startswith(NAS_PREFIX)


def publish_stage(root, relative, stage, size, checksum):
    # Share the delivery worker's checksum and no-overwrite behavior.
    from .nas_sync import publish_without_overwrite, verify

    target = library.media_path(root, relative)
    if target.is_file():
        verify(target, size, checksum)
        stage.unlink(missing_ok=True)
    else:
        verify(stage, size, checksum)
        publish_without_overwrite(stage, target)


def record_delivery(db, media_id, relative, checksum, publication_key=None):
    from . import nas_autopublish
    nas_numbers.attach(db, media_id, publication_key)
    name = relative[len(NAS_PREFIX):]
    db.execute("INSERT INTO nas_deliveries(media_id,filename,sha256,delivered) VALUES(?,?,?,1) "
               "ON CONFLICT(media_id) DO UPDATE SET filename=excluded.filename,sha256=excluded.sha256,"
               "source_stamp=NULL,delivered=1,retry_at=0,last_error=''",
               (media_id, name, checksum))
    db.execute("UPDATE nas_client_start SET pending=1,state='pending',retry_at=0,last_error='' "
               "WHERE singleton=1 AND pending=0")
    if relative.startswith(nas_autopublish.PREFIX):
        db.execute("INSERT OR IGNORE INTO nas_mobile_publish_jobs(media_id) VALUES(?)", (media_id,))
