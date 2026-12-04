"""流式导入媒体，在数据库与文件系统之间保留可恢复的发布记录。"""

import hashlib
import os
import re
import sqlite3
import struct
import threading
import uuid
from pathlib import Path

from . import library, nas_storage


FORMATS = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
           ".webm": "video/webm", ".mkv": "video/x-matroska"}
MAX_BYTES = 16 * 1024**3
CHUNK = 512 * 1024
UPLOAD_NAME = re.compile(r"import-[a-f0-9]{32}\.(mp4|m4v|mov|webm|mkv)\.upload")
IMPORT_LOCK = threading.Lock()


def check_container(path, extension):
    with path.open("rb") as stream:
        if extension in (".mkv", ".webm"):
            header = stream.read(65536)
            if header.startswith(b"\x1a\x45\xdf\xa3") and b"\x18\x53\x80\x67" in header:
                return
        else:
            length = os.fstat(stream.fileno()).st_size
            found = set()
            while stream.tell() < length:
                begin = stream.tell()
                head = stream.read(8)
                if len(head) != 8:
                    break
                size, name = struct.unpack(">I4s", head)
                if size == 1:
                    extended = stream.read(8)
                    if len(extended) != 8:
                        break
                    size = int.from_bytes(extended, "big")
                elif size == 0:
                    size = length - begin
                end = begin + size
                if end < stream.tell() or end > length:
                    break
                found.add(name)
                if {b"moov", b"mdat"} <= found:
                    return
                stream.seek(end)
    raise ValueError("文件容器无效或不完整")


def restore_upload(root, db, media_id, relative, stage, size, checksum):
    target = library.media_path(root, relative)
    needs_repair = not target.is_file() or target.stat().st_size != size
    if nas_storage.is_primary_path(relative):
        nas_storage.publish_stage(root, relative, stage, size, checksum)
        if needs_repair:
            nas_storage.record_delivery(db, media_id, relative, checksum)
    elif needs_repair:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(stage), str(target))


def save_upload(root, item_id, filename, coverage, length, source, *, before_publish=None):
    ext = Path(filename).suffix.lower()
    if ext not in FORMATS or coverage not in ("full", "clip"):
        raise ValueError("支持 MP4、M4V、MOV、WebM、MKV；文件范围必须是 full 或 clip")
    if not 0 < length <= MAX_BYTES:
        raise ValueError("文件为空或超过 16 GiB")
    with library.connection(root) as db:
        if not db.execute("SELECT 1 FROM active_items WHERE item_id=?", (item_id,)).fetchone():
            raise KeyError("收藏不存在")
    stage = root / "pending" / ("import-{}{}.upload".format(uuid.uuid4().hex, ext))
    digest = hashlib.sha256()
    owned = True
    superseded = None
    try:
        with stage.open("xb") as output:
            remaining = length
            while remaining:
                block = source.read(min(remaining, CHUNK))
                if not block:
                    raise ValueError("接收文件中断")
                output.write(block)
                digest.update(block)
                remaining -= len(block)
            output.flush()
            os.fsync(output.fileno())
        check_container(stage, ext)
        checksum = digest.hexdigest()
        key = "import/{}/{}/{}/{}".format(item_id, coverage, checksum, length)
        with IMPORT_LOCK:
            with library.connection(root) as db:
                db.execute("BEGIN IMMEDIATE")
                # The collection may have been removed while the body was streaming.
                item = db.execute("SELECT title FROM active_items WHERE item_id=?", (item_id,)).fetchone()
                if not item:
                    raise KeyError("收藏不存在")
                if before_publish is not None:
                    before_publish(db)
                previous = db.execute(
                    "SELECT j.job_id,j.input_path,m.media_id,m.relative_path FROM jobs j LEFT JOIN media_files m "
                    "ON j.job_id=m.job_id WHERE j.request_key=?", (key,)).fetchone()
                if previous and previous["media_id"]:
                    restore_upload(root, db, previous["media_id"], previous["relative_path"], stage, length, checksum)
                    return previous["media_id"]
                if previous:
                    job_id = previous["job_id"]
                    if UPLOAD_NAME.fullmatch(previous["input_path"]):
                        superseded = stage.with_name(previous["input_path"])
                    db.execute("UPDATE jobs SET input_path=?,state='pending',last_error=NULL WHERE job_id=?",
                               (stage.name, job_id))
                else:
                    job_id = db.execute("INSERT INTO jobs(request_key,item_id,kind,input_path) VALUES(?,?,'import',?)",
                                        (key, item_id, stage.name)).lastrowid
                    nas_storage.reserve(db, root, "desktop/{}".format(job_id), item["title"], ext,
                                        item_id=item_id, coverage=coverage)
            owned = False  # 文件已交给持久化任务；进程中断时由该任务恢复。
            if superseded is not None:
                try:
                    superseded.unlink(missing_ok=True)
                except OSError:
                    pass  # 启动恢复会清理没有任务持有的暂存文件。
            return publish(root, job_id)
    finally:
        if owned:
            stage.unlink(missing_ok=True)


def publish(root, job_id):
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT j.* FROM jobs j JOIN active_items i ON i.item_id=j.item_id "
                         "WHERE j.job_id=? AND j.kind='import' AND j.state<>'cancelled'", (job_id,)).fetchone()
        if not job or not UPLOAD_NAME.fullmatch(job["input_path"]):
            raise ValueError("待导入文件记录无效")
        _, item, coverage, digest, length = job["request_key"].split("/")
        if str(job["item_id"]) != item or coverage not in ("clip", "full") or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("待导入任务记录无效")
        stage = root / "pending" / job["input_path"]
        ext = Path(stage.stem).suffix
        size = int(length)
        relative = nas_storage.reserved(db, "desktop/{}".format(job_id))
        if relative is not None:
            nas_storage.publish_stage(root, relative, stage, size, digest)
        else:
            relative = "{}/{}{}".format(item, job_id, ext)
            target = library.media_path(root, relative)
            if stage.is_file():
                if stage.stat().st_size != size:
                    raise ValueError("候选文件大小变化，请重新导入")
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(str(stage), str(target))
            if not target.is_file() or target.stat().st_size != size:
                raise ValueError("候选文件缺失，请重新导入")
        result = db.execute("INSERT INTO media_files(item_id,job_id,coverage,relative_path,byte_size) VALUES(?,?,?,?,?)",
                            (int(item), job_id, coverage, relative, size))
        if nas_storage.is_primary_path(relative):
            nas_storage.record_delivery(db, result.lastrowid, relative, digest, "desktop/{}".format(job_id))
        db.execute("UPDATE jobs SET state='done', last_error=NULL WHERE job_id=?", (job_id,))
        return result.lastrowid


def recover(root):
    with library.connection(root) as db:
        pending = db.execute("SELECT job_id,input_path FROM jobs WHERE kind='import' AND state IN ('pending','retry') "
                             "AND request_key LIKE 'import/%'").fetchall()
    kept = set()
    for job in pending:
        try:
            publish(root, job["job_id"])
        except (OSError, ValueError, sqlite3.Error) as exc:
            kept.add(job["input_path"])
            with library.connection(root) as db:
                db.execute("UPDATE jobs SET state='needs_action',last_error=? WHERE job_id=?",
                           (str(exc)[:300], job["job_id"]))
    with library.connection(root) as db:
        kept.update(row[0] for row in db.execute("SELECT input_path FROM jobs WHERE kind='import' AND state='needs_action'"))
    for stage in (root / "pending").iterdir():
        if stage.name not in kept and UPLOAD_NAME.fullmatch(stage.name) and stage.is_file() and not stage.is_symlink():
            stage.unlink()
