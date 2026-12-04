"""A paired phone's library view and crash-recoverable local video imports."""

import hashlib
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import catalog_metadata, library, media, nas_numbers, nas_storage
from .recording_queue import KEY_PREFIX


RECEIPTS = """CREATE TABLE IF NOT EXISTS phone_imports (
    import_id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL, extension TEXT NOT NULL,
    digest TEXT NOT NULL, byte_size INTEGER NOT NULL, stage_name TEXT,
    media_id INTEGER UNIQUE REFERENCES media_files(media_id))"""
STAGE = re.compile(r"phone-[0-9a-f]{32}\.part")


def list_items(root, *, nas_only=False):
    with library.connection(root) as db:
        db.execute("BEGIN")
        items = {}
        for row in db.execute(
                "SELECT i.item_id,i.title,i.platform,i.content_type,i.watch_state,i.last_position_seconds,"
                "j.state,j.available_at,"
                "(SELECT s.raw_share_text FROM submissions s WHERE s.item_id=i.item_id "
                "ORDER BY s.source_seq LIMIT 1) AS raw_share_text FROM active_items i "
                "LEFT JOIN jobs j ON j.request_key=?||i.item_id ORDER BY i.created_at DESC,i.item_id DESC",
                (KEY_PREFIX,)):
            item_id = row["item_id"]
            items[item_id] = {"item_id": item_id, "title": library.display_title(row["title"], row["raw_share_text"]),
                              "platform": row["platform"], "content_type": row["content_type"], "media": [], "nas_files": [],
                              "watch_state": row["watch_state"], "last_position_seconds": row["last_position_seconds"],
                              "recording_state": None if row["content_type"] == "image_text" else row["state"] or "pending"}
            if items[item_id]["recording_state"] == "retry" and row["available_at"]:
                items[item_id]["recording_next_retry_at"] = row["available_at"]
        nas_labels = nas_numbers.saved(db)
        for row in db.execute(
                "SELECT m.* FROM media_files m JOIN active_items i ON i.item_id=m.item_id "
                "ORDER BY (m.coverage='full') DESC, m.media_id DESC"):
            item = items[row["item_id"]]
            file = {"media_id": row["media_id"], "coverage": row["coverage"]}
            if row["media_id"] in nas_labels:
                file["nas_number"] = nas_labels[row["media_id"]]
                item["nas_files"].append(dict(file))
            if not nas_only:
                try:
                    path = library.media_path(root, row["relative_path"])
                    if not path.is_file() or path.stat().st_size != row["byte_size"]:
                        continue
                except (ValueError, OSError):
                    continue
            file.update(byte_size=row["byte_size"], play_url="/v1/mobile/media/" + str(row["media_id"]))
            item["media"].append(file)
            if row["coverage"] == "full":
                item["recording_state"] = "done"
                item.pop("recording_next_retry_at", None)
    for item in items.values():
        if item["recording_state"] == "done" and not any(m["coverage"] == "full" for m in item["media"]):
            item["recording_state"] = "needs_action"
    return catalog_metadata.decorate_items(root, list(items.values()), "/v1/mobile/covers/")


def _stage(root, name):
    if not isinstance(name, str) or not STAGE.fullmatch(name):
        raise ValueError("手机上传缓存记录无效")
    return root / "pending" / name


@contextmanager
def _receive(root):
    # Windows prevents unlink while open. On Unix an advisory lock gives the
    # startup cleanup in a second process the same view of live transfers.
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        path = _stage(root, "phone-" + uuid.uuid4().hex + ".part")
        output = path.open("xb")
        if os.name != "nt":
            import fcntl
            fcntl.flock(output, fcntl.LOCK_EX)
    try:
        yield path, output
    finally:
        output.close()
        # Keep a completed transfer only if a durable receipt still owns it.
        with library.connection(root) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM phone_imports WHERE stage_name=?", (path.name,)).fetchone():
                path.unlink(missing_ok=True)


def _publish(root, db, receipt, replacement=None):
    previous = receipt["media_id"]
    if previous is not None:
        row = db.execute("SELECT m.item_id,m.relative_path FROM media_files m JOIN active_items i "
                         "ON i.item_id=m.item_id WHERE m.media_id=?", (previous,)).fetchone()
        if row is None:
            raise KeyError("这次导入的收藏已经删除")
        if replacement is not None:
            media.restore_upload(root, db, previous, row["relative_path"], replacement,
                                 receipt["byte_size"], receipt["digest"])
        return {"item_id": row["item_id"], "media_id": previous}

    stage = _stage(root, receipt["stage_name"])
    relative = nas_storage.reserved(db, "phone/" + receipt["import_id"])
    if relative is not None:
        nas_storage.publish_stage(root, relative, stage, receipt["byte_size"], receipt["digest"])
    else:
        relative = "phone/{}{}".format(receipt["import_id"], receipt["extension"])
        target = library.media_path(root, relative)
        if stage.is_file():
            if stage.stat().st_size != receipt["byte_size"]:
                raise ValueError("暂存的视频大小发生变化")
            target.parent.mkdir(exist_ok=True, parents=True)
            os.replace(str(stage), str(target))
        elif not target.is_file() or target.stat().st_size != receipt["byte_size"]:
            raise FileNotFoundError("没有找到完整的手机上传文件")
        else:
            # Only recovery takes this path. Confirm the file left by the old
            # transaction before exposing it under a new committed item id.
            content = hashlib.sha256()
            with target.open("rb") as saved:
                for chunk in iter(lambda: saved.read(media.CHUNK), b""):
                    content.update(chunk)
            if content.hexdigest() != receipt["digest"]:
                raise ValueError("已暂存的视频校验失败")
    # A crash after rename and before the SQLite commit leaves this receipt
    # and the deterministic target. No item becomes visible before both exist.
    item_id = db.execute("INSERT INTO items(content_type,title) VALUES('video',?)",
                         (receipt["title"],)).lastrowid
    key = "import/{}/full/{}/{}".format(item_id, receipt["digest"], receipt["byte_size"])
    job_id = db.execute("INSERT INTO jobs(request_key,item_id,kind,input_path,state) VALUES(?,?,'import',?,'done')",
                        (key, item_id, stage.name)).lastrowid
    media_id = db.execute("INSERT INTO media_files(item_id,job_id,coverage,relative_path,byte_size) "
                          "VALUES(?,?,'full',?,?)", (item_id, job_id, relative, receipt["byte_size"])).lastrowid
    if nas_storage.is_primary_path(relative):
        nas_storage.record_delivery(db, media_id, relative, receipt["digest"], "phone/" + receipt["import_id"])
    db.execute("UPDATE phone_imports SET media_id=?,stage_name=NULL WHERE import_id=?",
               (media_id, receipt["import_id"]))
    return {"item_id": item_id, "media_id": media_id}


def import_file(root, import_id, filename, length, stream):
    try:
        if not isinstance(import_id, str) or str(uuid.UUID(import_id)) != import_id:
            raise ValueError()
    except ValueError:
        raise ValueError("导入编号必须为标准小写 UUID") from None
    if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
            or re.search(r"[/\\\x00-\x1f\x7f]", filename)):
        raise ValueError("请选择有效的视频文件名")
    name = Path(filename.strip())
    ext = name.suffix.lower()
    if ext not in media.FORMATS:
        raise ValueError("支持 MP4、M4V、MOV、WebM 和 MKV 视频")
    if type(length) is not int or not 0 < length <= media.MAX_BYTES:
        raise ValueError("文件为空或超过 16 GiB")
    with library.connection(root) as db:
        db.execute(RECEIPTS)
    with _receive(root) as (stage, output):
        digest = hashlib.sha256()
        remaining = length
        while remaining:
            chunk = stream.read(min(remaining, media.CHUNK))
            if not chunk or len(chunk) > remaining:
                raise ValueError("文件未完整上传")
            output.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        output.flush()
        os.fsync(output.fileno())
        media.check_container(stage, ext)
        checksum = digest.hexdigest()
        with library.connection(root) as db:
            db.execute("BEGIN IMMEDIATE")
            # The lock prevents recovery from treating a closed stage as
            # abandoned before its receipt is committed.
            output.close()
            receipt = db.execute("SELECT * FROM phone_imports WHERE import_id=?", (import_id,)).fetchone()
            if receipt is None:
                db.execute("INSERT INTO phone_imports(import_id,title,extension,digest,byte_size,stage_name) "
                           "VALUES(?,?,?,?,?,?)", (import_id, name.stem, ext, checksum, length, stage.name))
                # This new upload receipt will create its own collection item at publication.
                nas_storage.reserve(db, root, "phone/" + import_id, name.stem, ext, new_item=True)
            elif (receipt["title"], receipt["extension"], receipt["digest"], receipt["byte_size"]) != (
                    name.stem, ext, checksum, length):
                raise ValueError("该导入编号已用于另一个文件")
            elif receipt["media_id"] is not None:
                return _publish(root, db, receipt, replacement=stage)
            elif not _stage(root, receipt["stage_name"]).is_file():
                db.execute("UPDATE phone_imports SET stage_name=? WHERE import_id=?", (stage.name, import_id))
        with library.connection(root) as db:
            db.execute("BEGIN IMMEDIATE")
            receipt = db.execute("SELECT * FROM phone_imports WHERE import_id=?", (import_id,)).fetchone()
            return _publish(root, db, receipt)


def recover(root):
    """Run at startup of the inbox serving this library, before taking phone requests."""
    library.initialize(root)
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(RECEIPTS)
        kept = set()
        for row in db.execute("SELECT * FROM phone_imports WHERE media_id IS NULL").fetchall():
            try:
                _publish(root, db, row)
            except (OSError, ValueError) as exc:
                if nas_storage.reserved(db, "phone/" + row["import_id"]) is not None:
                    kept.add(row["stage_name"])
                elif isinstance(exc, (FileNotFoundError, ValueError)):
                    # A backup includes only committed media. The phone may repeat the transfer.
                    db.execute("DELETE FROM phone_imports WHERE import_id=?", (row["import_id"],))
                else:
                    raise
        for path in (root / "pending").iterdir():
            if path.name in kept or not STAGE.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            try:
                if os.name == "nt":
                    path.unlink()
                else:
                    import fcntl
                    with path.open("rb") as source:
                        fcntl.flock(source, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        path.unlink()
            except (FileNotFoundError, PermissionError, BlockingIOError):
                pass
