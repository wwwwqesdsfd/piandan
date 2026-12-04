"""Reconnect catalogued files that the owner moved into the shared mobile folder."""

from . import library, nas_autopublish, nas_storage, nas_sync


CANDIDATES = """
    SELECT m.media_id,m.relative_path,m.byte_size,m.coverage,d.filename,d.sha256
    FROM media_files m JOIN active_items i USING(item_id) JOIN nas_deliveries d USING(media_id)
    WHERE d.delivered=1 AND m.relative_path=?||d.filename AND instr(d.filename,'/')=0
          AND length(d.sha256)=64
"""


def reconcile(root, stopped=lambda: False):
    """Update receipts only after the physical file matches its original checksum."""
    with library.connection(root) as db:
        if not nas_storage.enabled(db, root):
            return []
        rows = db.execute(CANDIDATES, (library.NAS_PREFIX,)).fetchall()
    repaired = []
    for row in rows:
        if stopped():
            break
        try:
            if _reconnect(root, row):
                repaired.append(row["media_id"])
        except (OSError, ValueError):
            # Files that are still syncing, changed, or no longer present retain their records.
            continue
    return repaired


def _reconnect(root, row):
    old_relative = row["relative_path"]
    old = library.media_path(root, old_relative)
    if old.exists():
        return False
    new_relative = nas_autopublish.PREFIX + row["filename"]
    candidate = library.media_path(root, new_relative)
    stamp = nas_sync.stamp(candidate.lstat())
    nas_sync.verify(candidate, row["byte_size"], row["sha256"])
    new_name = new_relative[len(library.NAS_PREFIX):]
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        latest = db.execute(CANDIDATES + " AND m.media_id=?", (library.NAS_PREFIX, row["media_id"])).fetchone()
        if latest != row or library.media_path(root, old_relative).exists():
            return False
        if nas_sync.stamp(library.media_path(root, new_relative).lstat()) != stamp:
            return False
        # Reservations and delivery aliases also belong to their first media record.
        occupied = db.execute(
            "SELECT 1 FROM media_files WHERE relative_path=? UNION ALL "
            "SELECT 1 FROM nas_media_paths WHERE relative_path=? UNION ALL "
            "SELECT 1 FROM nas_deliveries WHERE filename=? COLLATE NOCASE LIMIT 1",
            (new_relative, new_relative, new_name)).fetchone()
        if occupied:
            return False
        db.execute("UPDATE media_files SET relative_path=? WHERE media_id=?", (new_relative, row["media_id"]))
        db.execute("UPDATE nas_media_paths SET relative_path=? WHERE relative_path=?", (new_relative, old_relative))
        db.execute("UPDATE nas_deliveries SET filename=? WHERE media_id=?", (new_name, row["media_id"]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nas_move_cleanup'").fetchone():
            db.execute("UPDATE nas_move_cleanup SET nas_path=? WHERE media_id=? AND nas_path=? AND sha256=?",
                       (new_relative, row["media_id"], old_relative, row["sha256"]))
        if row["coverage"] == "full" and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nas_mobile_publish_settings'").fetchone():
            db.execute("INSERT OR IGNORE INTO nas_mobile_publish_jobs(media_id) "
                       "SELECT ? FROM nas_mobile_publish_settings WHERE singleton=1", (row["media_id"],))
    return True
