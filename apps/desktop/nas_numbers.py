"""Persistent file numbers shared by NAS storage, delivery and both catalog views."""


def label(serial):
    return "PD-{:06d}".format(serial)


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS nas_video_numbers ("
               "serial INTEGER PRIMARY KEY AUTOINCREMENT, publication_key TEXT UNIQUE, "
               "media_id INTEGER UNIQUE REFERENCES media_files(media_id), "
               "CHECK(publication_key IS NOT NULL OR media_id IS NOT NULL))")
    if _has_table(db, "nas_deliveries"):
        # Assign once to files already managed by an older version. Keep their actual filenames.
        db.execute("INSERT INTO nas_video_numbers(media_id) SELECT m.media_id FROM media_files m "
                   "JOIN active_items i USING(item_id) LEFT JOIN nas_deliveries d USING(media_id) "
                   "WHERE (m.relative_path GLOB 'nas/*' OR d.delivered=1) AND NOT EXISTS "
                   "(SELECT 1 FROM nas_video_numbers n WHERE n.media_id=m.media_id) ORDER BY m.media_id")


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def for_media(db, media_id):
    row = db.execute("SELECT serial FROM nas_video_numbers WHERE media_id=?", (media_id,)).fetchone()
    if row:
        return row[0]
    return db.execute("INSERT INTO nas_video_numbers(media_id) VALUES(?)", (media_id,)).lastrowid


def reserve(db, publication_key):
    # The caller owns the same write transaction that stores the reserved filename.
    return db.execute("INSERT INTO nas_video_numbers(publication_key) VALUES(?)", (publication_key,)).lastrowid


def attach(db, media_id, publication_key):
    if publication_key is not None:
        db.execute("UPDATE nas_video_numbers SET media_id=? WHERE publication_key=? AND media_id IS NULL",
                   (media_id, publication_key))
    # Pending receipts created before the numbering upgrade have no reservation.
    for_media(db, media_id)


def saved(db):
    if not _has_table(db, "nas_video_numbers") or not _has_table(db, "nas_deliveries"):
        return {}
    rows = db.execute("SELECT n.media_id,n.serial FROM nas_video_numbers n JOIN media_files m USING(media_id) "
                      "LEFT JOIN nas_deliveries d USING(media_id) WHERE m.relative_path GLOB 'nas/*' OR d.delivered=1")
    return {media_id: label(serial) for media_id, serial in rows}
