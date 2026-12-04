"""Deliver finished media into the dedicated Windows folder watched by UGREEN."""

import hashlib
import os
import re
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from threading import Event, Lock, Thread

from . import library, media, nas_autopublish, nas_numbers, nas_storage


FOLDER = library.NAS_FOLDER
is_link = library.is_link
IMPORT_KEY = re.compile(r"import/\d+/(?:full|clip)/([a-f0-9]{64})/(\d+)")
INVALID_COMPONENT = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
SCHEMA = """
CREATE TABLE IF NOT EXISTS nas_delivery_settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    destination TEXT NOT NULL,
    after_media_id INTEGER NOT NULL,
    namespace TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nas_deliveries (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(media_id),
    filename TEXT NOT NULL,
    sha256 TEXT,
    source_stamp TEXT,
    delivered INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    attempted_at INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS nas_client_start (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    pending INTEGER NOT NULL CHECK(pending IN (0,1)),
    retry_at INTEGER NOT NULL,
    state TEXT NOT NULL,
    last_error TEXT NOT NULL
);
INSERT OR IGNORE INTO nas_client_start VALUES(1,0,0,'idle','');
"""
ELIGIBLE = """
    FROM media_files m
    JOIN active_items i ON i.item_id=m.item_id
    JOIN nas_delivery_settings s ON s.singleton=1 AND m.media_id>s.after_media_id
    LEFT JOIN nas_deliveries d ON d.media_id=m.media_id
"""


class DeliveryError(ValueError):
    pass


class SourceChanged(DeliveryError):
    pass


class DeliveryPaused(Exception):
    pass


def plain_directory(path):
    for current in (path, *path.parents):
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or is_link(info):
            raise DeliveryError("请选择实体磁盘上的 NAS 同步目录。")


def stamp(info):
    return ":".join(str(value) for value in
                    (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def filename_for(title, serial, relative_path):
    short_title = " ".join(INVALID_COMPONENT.sub(" ", library.display_title(title)).split())[:72].rstrip(". ")
    suffix = Path(relative_path).suffix.lower()
    return "{} - {}{}".format(nas_numbers.label(serial), short_title or "视频", suffix)


def verify(path, size, checksum):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or is_link(info) or info.st_size != size:
        raise DeliveryError("投递目录中已有同名文件，大小或类型不一致。")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(media.CHUNK), b""):
            digest.update(chunk)
    if digest.hexdigest() != checksum or stamp(path.lstat()) != stamp(info):
        raise DeliveryError("投递文件内容校验失败，已保留原视频。")


def publish_without_overwrite(stage, destination):
    if os.name == "nt":
        # Windows rename fails when the target exists. Both folders are on the same disk.
        stage.rename(destination)
    else:
        os.link(str(stage), str(destination))
        stage.unlink()


class NasSync:
    def __init__(self, root, launcher=None):
        self.root = Path(root)
        self.launcher = launcher
        self.destination = self.root.parent / FOLDER
        self.stop = Event()
        self.wake = Event()
        self.run_lock = Lock()
        self.client_lock = Lock()
        self.thread = None
        with library.connection(self.root) as db:
            db.executescript(SCHEMA + nas_autopublish.SCHEMA)
            nas_numbers.initialize(db)

    def configure(self, destination, include_existing=False):
        if (not isinstance(destination, str) or not Path(destination).is_absolute()
                or Path(destination) != self.destination):
            raise ValueError("请选择片单数据目录旁的“NAS同步”文件夹。")
        if type(include_existing) is not bool:
            raise ValueError("是否投递旧视频需要布尔值。")
        try:
            plain_directory(self.destination)
        except OSError as exc:
            raise ValueError("指定的本机投递目录暂不可用，请先创建并打开它。") from exc
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            after = db.execute("SELECT coalesce(max(media_id),0) FROM media_files").fetchone()[0]
            db.execute("INSERT OR IGNORE INTO nas_delivery_settings VALUES(1,?,?,?)",
                       (str(self.destination), 0 if include_existing else after, uuid.uuid4().hex))
            db.execute("UPDATE nas_delivery_settings SET destination=?", (str(self.destination),))
            if include_existing:
                db.execute("UPDATE nas_delivery_settings SET after_media_id=0")
        self.wake.set()
        return self.status()

    def status(self):
        with library.connection(self.root) as db:
            settings = db.execute("SELECT destination FROM nas_delivery_settings").fetchone()
            enabled = bool(settings and Path(settings[0]) == self.destination)
            primary = enabled and nas_storage.enabled(db, self.root)
            pending, delivered, issue = 0, 0, None
            if enabled:
                pending, delivered = db.execute(
                    "SELECT count(CASE WHEN coalesce(d.delivered,0)=0 THEN 1 END), "
                    "count(CASE WHEN d.delivered=1 THEN 1 END)" + ELIGIBLE).fetchone()
                issue = db.execute("SELECT d.last_error" + ELIGIBLE +
                                   "WHERE d.last_error<>'' ORDER BY d.attempted_at DESC, m.media_id DESC LIMIT 1").fetchone()
            client = db.execute("SELECT state,last_error FROM nas_client_start WHERE singleton=1").fetchone()
        return {"enabled": enabled, "destination": str(self.destination), "primary_storage": primary,
                "pending": pending, "delivered": delivered, "last_error": issue[0] if issue else "",
                "running": self.run_lock.locked(), "auto_publish": nas_autopublish.status(self.root),
                "client_launch": {"configured": self.launcher is not None, "state": client["state"],
                                  "message": client["last_error"]}}

    def prepare_recording(self):
        if self.launcher is None:
            return
        with self.client_lock:
            with library.connection(self.root) as db:
                configured = db.execute("SELECT 1 FROM nas_delivery_settings WHERE destination=?",
                                        (str(self.destination),)).fetchone()
            if configured:
                self._ensure_client()

    def _ensure_client(self):
        try:
            state = self.launcher.ensure_running()
        except OSError as exc:
            error = (str(exc) or "绿联私有云暂时无法启动。")[:180]
            with library.connection(self.root) as db:
                db.execute("UPDATE nas_client_start SET state='error', retry_at=?, last_error=? WHERE singleton=1",
                           (int(time.time()) + 60, error))
            raise
        else:
            with library.connection(self.root) as db:
                db.execute("UPDATE nas_client_start SET pending=0, retry_at=0, state=?,last_error='' WHERE singleton=1",
                           (state,))

    def _start_client_if_due(self):
        if self.launcher is None:
            return False
        with self.client_lock:
            with library.connection(self.root) as db:
                due = db.execute(
                    "SELECT 1 FROM nas_client_start c JOIN nas_delivery_settings s USING(singleton) "
                    "WHERE c.pending=1 AND c.retry_at<=? AND s.destination=?",
                    (int(time.time()), str(self.destination))).fetchone()
            if not due or self.stop.is_set():
                return False
            try:
                self._ensure_client()
            except OSError:
                pass  # The launch failure already scheduled the next check.
            return True

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()
        self.thread = Thread(target=self._loop, name="nas-delivery", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=6)

    def _loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if self.run_one():
                    continue
            except (OSError, sqlite3.Error):
                pass
            self.wake.wait(5)

    def _next(self):
        now = int(time.time())
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT m.media_id,m.relative_path,m.byte_size,i.title,s.namespace,s.destination,d.filename,d.sha256,d.source_stamp,"
                "d.attempts,j.request_key" + ELIGIBLE +
                "LEFT JOIN jobs j ON j.job_id=m.job_id "
                "WHERE coalesce(d.delivered,0)=0 AND coalesce(d.retry_at,0)<=? "
                "ORDER BY coalesce(d.retry_at,0),m.media_id LIMIT 1", (now,)).fetchone()
            if row is None or Path(row["destination"]) != self.destination:
                return None
            job = dict(row)
            serial = nas_numbers.for_media(db, job["media_id"])
            if job["filename"] is None:
                job["filename"] = filename_for(job["title"], serial, job["relative_path"])
                db.execute("INSERT INTO nas_deliveries(media_id,filename) VALUES(?,?)", (job["media_id"],job["filename"]))
            job["attempts"] = (job["attempts"] or 0) + 1
            return job

    def _stage(self, job):
        namespace = job["namespace"]
        if not re.fullmatch(r"[a-f0-9]{32}", namespace):
            raise DeliveryError("片单投递记录无效。")
        return self.root / "pending" / ("nas-{}-{}.part".format(namespace, job["media_id"]))

    def _copy(self, job, source, stage):
        # Stage outside the watched folder so UGREEN cannot see an incomplete video.
        stage.unlink(missing_ok=True)
        expected = IMPORT_KEY.fullmatch(job["request_key"] or "")
        digest = hashlib.sha256()
        count = 0
        try:
            with source.open("rb") as video, stage.open("xb") as output:
                opened = os.fstat(video.fileno())
                identity = (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
                for chunk in iter(lambda: video.read(media.CHUNK), b""):
                    if self.stop.is_set():
                        raise DeliveryPaused()
                    digest.update(chunk)
                    output.write(chunk)
                    count += len(chunk)
                output.flush()
                os.fsync(output.fileno())
                current = source.stat()
                # On Windows, descriptor and path queries can report different change times.
                if (stamp(opened) != stamp(os.fstat(video.fileno()))
                        or identity != (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                        or count != job["byte_size"]):
                    raise SourceChanged("原视频在复制时发生变化，稍后重试。")
            checksum = digest.hexdigest()
            if expected and (expected[1] != checksum or int(expected[2]) != count):
                raise SourceChanged("原视频与入库时的校验记录不一致。")
            verify(stage, count, checksum)
        except Exception:
            stage.unlink(missing_ok=True)
            raise
        source_stamp = stamp(current)
        with library.connection(self.root) as db:
            db.execute("UPDATE nas_deliveries SET sha256=?,source_stamp=? WHERE media_id=?",
                       (checksum, source_stamp, job["media_id"]))
        job["sha256"], job["source_stamp"] = checksum, source_stamp

    def _publish(self, job, source, stage):
        basename = job["filename"]
        if (Path(basename).name != basename or INVALID_COMPONENT.search(basename)
                or Path(basename).suffix.lower() not in media.FORMATS):
            raise DeliveryError("片单投递文件名无效。")
        target = self.destination / basename
        try:
            verify(target, job["byte_size"], job["sha256"])
            target_is_complete = True
        except FileNotFoundError:
            target_is_complete = False
        if not target_is_complete:
            try:
                verify(stage, job["byte_size"], job["sha256"])
            except FileNotFoundError:
                # A removed copy must not reappear because the app restarted between rename and receipt.
                self._record_failure(job, "上次投递结果待核对，已保留原视频。", retry_at=2**62)
                return
            except DeliveryError as exc:
                raise SourceChanged("暂存视频校验失败，稍后从原视频重新复制。") from exc
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if self.stop.is_set():
                raise DeliveryPaused()
            if not db.execute("SELECT 1" + ELIGIBLE + "WHERE m.media_id=?", (job["media_id"],)).fetchone():
                stage.unlink(missing_ok=True)
                return
            if not target_is_complete:
                if stamp(source.stat()) != job["source_stamp"]:
                    raise SourceChanged("原视频在投递前发生变化，稍后重试。")
                publish_without_overwrite(stage, target)
            else:
                stage.unlink(missing_ok=True)
            db.execute("UPDATE nas_deliveries SET delivered=1,last_error='' WHERE media_id=?", (job["media_id"],))
            if self.launcher is not None:
                db.execute("UPDATE nas_client_start SET pending=1,state='pending',retry_at=0,last_error='' "
                           "WHERE singleton=1 AND pending=0")

    def _record_failure(self, job, message, *, retry_at=None):
        now = int(time.time())
        when = retry_at if retry_at is not None else now + min(300, 5 * 2**min(job["attempts"]-1, 6))
        with library.connection(self.root) as db:
            db.execute("UPDATE nas_deliveries SET attempts=?,attempted_at=?,retry_at=?,last_error=? WHERE media_id=?",
                       (job["attempts"], now, when, message, job["media_id"]))

    def run_one(self):
        if self.stop.is_set() or not self.run_lock.acquire(blocking=False):
            return False
        try:
            if self._start_client_if_due():
                return True
            job = self._next()
            if job is None:
                return nas_autopublish.run_one(self.root)
            try:
                plain_directory(self.destination)
                stage = self._stage(job)
                source = library.media_path(self.root, job["relative_path"])
                if not job["sha256"]:
                    self._copy(job, source, stage)
                self._publish(job, source, stage)
            except SourceChanged as exc:
                # Clear the prepared receipt before discarding the pending file.
                with library.connection(self.root) as db:
                    db.execute("UPDATE nas_deliveries SET sha256=NULL,source_stamp=NULL WHERE media_id=?",
                               (job["media_id"],))
                stage.unlink(missing_ok=True)
                self._record_failure(job, str(exc))
            except DeliveryPaused:
                pass
            except DeliveryError as exc:
                self._record_failure(job, str(exc))
            except FileNotFoundError:
                self._record_failure(job, "投递文件夹或原视频暂时不可用，稍后自动重试。")
            except (OSError, ValueError):
                self._record_failure(job, "暂时无法写入本机投递目录，稍后自动重试。")
            return True
        finally:
            self.run_lock.release()
