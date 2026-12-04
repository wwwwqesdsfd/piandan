"""Durable background recording jobs for a single desktop library."""

import time
import uuid
from pathlib import Path

from . import library, media, nas_playback


KEY_PREFIX = "background-record/"
RETRY_DELAYS = (15, 60, 300, 900)
XHS_LOGIN_WAIT = "等待小红书登录，登录成功后片单会自动继续。"
XHS_ACCESS_WAIT = "小红书提示当前网络存在风险，限制了网页访问。在电脑片单重新连接小红书账号后，片单会再试一次。"
XHS_WAIT_REASONS = {XHS_LOGIN_WAIT: "xhs_login", XHS_ACCESS_WAIT: "xhs_access_restricted"}
XHS_PROFILE_BUSY = "小红书浏览器正在使用，片单会自动重试。"
NO_PLAYER_ERROR = "后台浏览器未找到这条作品的播放器"
XHS_JOBS = ("kind='record' AND request_key=?||item_id AND item_id IN "
            "(SELECT item_id FROM active_items WHERE platform='xiaohongshu' AND content_type<>'image_text')")
# The instance lock owns the worker lifetime. Startup explicitly recovers its
# previous lease; elapsed wall time alone must not start a second recording.
LEASE_SECONDS = 24 * 60 * 60


class _RecordingChanged(Exception):
    pass


class RecordingQueue:
    def __init__(self, root):
        self.root = Path(root)
        with library.connection(self.root) as db:
            db.execute("CREATE TABLE IF NOT EXISTS recording_settings ("
                       "singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
                       "enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))")
            db.execute("INSERT OR IGNORE INTO recording_settings VALUES(1,1)")
            db.execute("CREATE TABLE IF NOT EXISTS recording_xhs_login ("
                       "singleton INTEGER PRIMARY KEY CHECK(singleton=1),login_id TEXT NOT NULL)")
            first = db.execute("INSERT OR IGNORE INTO recording_xhs_login VALUES(1,'')").rowcount
            if first:
                # Old releases only had an anonymous browser. Diagnose these failures once.
                db.execute("UPDATE jobs SET state='pending',available_at=0,attempt_count=0,last_error=NULL "
                           "WHERE state IN ('failed','needs_action') AND last_error IN (?,?,?) AND " + XHS_JOBS,
                           (NO_PLAYER_ERROR, "来源站点要求先登录才能播放", "原作品要求登录后才能播放", KEY_PREFIX))

    def xhs_login_completed(self, login_id):
        if not login_id:
            return
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE recording_xhs_login SET login_id=? WHERE singleton=1 AND login_id<>?",
                          (login_id, login_id)).rowcount:
                db.execute("UPDATE jobs SET state='pending',available_at=0,attempt_count=0,last_error=NULL "
                           "WHERE ((state='needs_action' AND last_error IN (?,?)) OR (state='retry' AND last_error=?)) "
                           "AND " + XHS_JOBS, (XHS_LOGIN_WAIT, XHS_ACCESS_WAIT, XHS_PROFILE_BUSY, KEY_PREFIX))

    def wait_for_xhs_session(self, job, message):
        if message not in XHS_WAIT_REASONS:
            raise ValueError("无法识别小红书任务暂停的原因")
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._current(db, job):
                return False
            generation = db.execute("SELECT login_id FROM recording_xhs_login WHERE singleton=1").fetchone()[0]
            if generation != job["xhs_login_id"]:
                # Login already completed while this job was in flight. Try with the new session.
                self._transition(db, job, "pending", refund_attempt=True)
                return False
            return self._transition(db, job, "needs_action", message)

    def xhs_waiting_count(self):
        with library.connection(self.root) as db:
            rows = db.execute("SELECT item_id FROM jobs WHERE state='needs_action' AND last_error=? AND " + XHS_JOBS,
                              (XHS_LOGIN_WAIT, KEY_PREFIX))
            return sum(not self._has_full_media(db, row["item_id"]) for row in rows)

    def enabled(self):
        with library.connection(self.root) as db:
            return bool(db.execute("SELECT enabled FROM recording_settings WHERE singleton=1").fetchone()[0])

    def set_enabled(self, value):
        if type(value) is not bool:
            raise ValueError("后台录制开关需要布尔值")
        with library.connection(self.root) as db:
            db.execute("UPDATE recording_settings SET enabled=? WHERE singleton=1", (int(value),))
        return value

    def recover(self, retry_messages=()):
        """Recover under the desktop instance lock while there is no active worker job."""
        with library.connection(self.root) as db:
            db.execute("UPDATE jobs SET state='pending',lease_token=NULL,lease_expires_at=NULL,"
                       "attempt_count=MAX(0,attempt_count-1),available_at=0,last_error=NULL "
                       "WHERE kind='record' AND request_key=?||item_id AND state='running'", (KEY_PREFIX,))
            if retry_messages:
                placeholders = ",".join("?" for _ in retry_messages)
                db.execute("UPDATE jobs SET state='retry',available_at=? "
                           "WHERE kind='record' AND request_key=?||item_id AND state IN ('failed','needs_action') "
                           f"AND last_error IN ({placeholders}) AND item_id IN "
                           "(SELECT item_id FROM active_items WHERE content_type<>'image_text')",
                           (int(time.time()), KEY_PREFIX, *retry_messages))

    def _available(self, row):
        try:
            path = library.media_path(self.root, row["relative_path"])
            return path.is_file() and path.stat().st_size == row["byte_size"]
        except (OSError, ValueError):
            return False

    def _has_full_media(self, db, item_id):
        bound = nas_playback.bound_ids_in(db)
        rows = db.execute("SELECT media_id,relative_path,byte_size FROM media_files WHERE item_id=? AND coverage='full'",
                          (item_id,))
        return any(row["media_id"] in bound or self._available(row) for row in rows)

    @staticmethod
    def _discover(db):
        db.execute("INSERT INTO jobs(request_key,item_id,kind,authorization_basis) "
                   "SELECT ?||i.item_id,i.item_id,'record','用户启用的后台本地保存' FROM active_items i "
                   "WHERE i.content_type<>'image_text' AND NOT EXISTS "
                   "(SELECT 1 FROM jobs j WHERE j.request_key=?||i.item_id)", (KEY_PREFIX, KEY_PREFIX))
        # A user can change an image-note classification back to video.
        db.execute("UPDATE jobs SET state='pending',available_at=0,last_error=NULL,attempt_count=0 "
                   "WHERE kind='record' AND request_key=?||item_id AND state='cancelled' AND item_id IN "
                   "(SELECT item_id FROM active_items WHERE content_type<>'image_text')", (KEY_PREFIX,))

    def claim(self):
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT enabled FROM recording_settings WHERE singleton=1").fetchone()[0]:
                return None
            self._discover(db)
            now = int(time.time())
            candidates = db.execute(
                "SELECT i.*, d.source_url, j.job_id, j.attempt_count, (SELECT s.raw_share_text FROM submissions s "
                "WHERE s.item_id=i.item_id ORDER BY s.source_seq LIMIT 1) AS raw_share_text "
                "FROM jobs j JOIN active_items i ON j.item_id=i.item_id LEFT JOIN item_details d ON d.item_id=i.item_id "
                "WHERE j.request_key=?||j.item_id AND j.state IN ('pending','retry') AND j.available_at<=? "
                "AND i.content_type<>'image_text' ORDER BY j.available_at,j.job_id", (KEY_PREFIX, now))
            for row in candidates:
                if self._has_full_media(db, row["item_id"]):
                    db.execute("UPDATE jobs SET state='done',last_error=NULL WHERE job_id=?", (row["job_id"],))
                    continue
                job = dict(row)
                if job["platform"] == "xiaohongshu":
                    job["xhs_login_id"] = db.execute("SELECT login_id FROM recording_xhs_login WHERE singleton=1").fetchone()[0]
                job["token"] = uuid.uuid4().hex
                job["attempt_count"] += 1
                db.execute("UPDATE jobs SET state='running',lease_token=?,lease_expires_at=?,last_error=NULL,"
                           "attempt_count=? WHERE job_id=?",
                           (job["token"], now + LEASE_SECONDS, job["attempt_count"], job["job_id"]))
                return job
        return None

    @staticmethod
    def _transition(db, job, state, message=None, delay=0, refund_attempt=False):
        return db.execute(
            "UPDATE jobs SET state=?,last_error=?,available_at=?,lease_token=NULL,lease_expires_at=NULL,"
            "attempt_count=MAX(0,attempt_count-?) WHERE job_id=? AND state='running' AND lease_token=?",
            (state, message, int(time.time()) + delay, int(refund_attempt), job["job_id"], job["token"])).rowcount == 1

    def _current(self, db, job):
        row = db.execute("SELECT i.content_type,COALESCE(d.source_url,i.original_url) AS url FROM jobs j "
                         "JOIN active_items i ON i.item_id=j.item_id LEFT JOIN item_details d ON d.item_id=i.item_id "
                         "WHERE j.job_id=? AND j.state='running' AND j.lease_token=?",
                         (job["job_id"], job["token"])).fetchone()
        if not row:
            return False
        if row["content_type"] == "image_text":
            self._transition(db, job, "cancelled")
        elif self._has_full_media(db, job["item_id"]):
            self._transition(db, job, "done")
        elif row["url"] != (job["source_url"] or job["original_url"]):
            self._transition(db, job, "pending", refund_attempt=True)
        else:
            return True
        return False

    def is_current(self, job):
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            return self._current(db, job)

    def set_running_message(self, job, message):
        with library.connection(self.root) as db:
            db.execute("UPDATE jobs SET last_error=? WHERE job_id=? AND state='running' AND lease_token=?",
                       (message, job["job_id"], job["token"]))

    def finish(self, job, state, message=""):
        if state not in ("done", "retry", "needs_action", "failed"):
            raise ValueError("录制任务结果无效")
        delay = 0
        if state == "retry":
            delay = RETRY_DELAYS[min(job["attempt_count"], len(RETRY_DELAYS)) - 1]
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if state == "done":
                if not self._has_full_media(db, job["item_id"]):
                    raise ValueError("录制文件尚未保存")
            elif not self._current(db, job):
                return False
            return self._transition(db, job, state, str(message)[:300] or None, delay)

    def release(self, job):
        with library.connection(self.root) as db:
            return self._transition(db, job, "pending", refund_attempt=True)

    def publish(self, job, path):
        """Import a validated result. Return its media id, or None if the job became obsolete."""
        if not self.is_current(job):
            return None

        def guard(db):
            if not self._current(db, job):
                raise _RecordingChanged()

        path = Path(path)
        try:
            with path.open("rb") as stream:
                media_id = media.save_upload(self.root, job["item_id"], path.name, "full", path.stat().st_size,
                                             stream, before_publish=guard)
        except (_RecordingChanged, KeyError):
            # The import transaction rolls back when its guard declines a result.
            # Reconcile the worker lease in its own transaction.
            if not self.is_current(job):
                return None
            raise
        self.finish(job, "done")
        return media_id

    def retry(self, item_id):
        with library.connection(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT content_type FROM active_items WHERE item_id=?", (item_id,)).fetchone()
            if item is None:
                raise KeyError("收藏不存在")
            if item["content_type"] == "image_text":
                raise ValueError("图文收藏没有可录制的视频")
            if self._has_full_media(db, item_id):
                raise ValueError("这条收藏已有完整视频")
            self._discover(db)
            db.execute("UPDATE jobs SET state='pending',attempt_count=0,available_at=0,last_error=NULL "
                       "WHERE request_key=? AND state<>'running'", (KEY_PREFIX + str(item_id),))

    def statuses(self):
        with library.connection(self.root) as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT i.item_id,j.state,j.last_error,j.attempt_count,j.available_at FROM active_items i "
                              "LEFT JOIN jobs j ON j.request_key=?||i.item_id WHERE i.content_type<>'image_text'",
                              (KEY_PREFIX,)).fetchall()
            bound = nas_playback.bound_ids_in(db)
            full = {row["item_id"] for row in db.execute(
                "SELECT m.item_id,m.media_id,m.relative_path,m.byte_size FROM media_files m "
                "JOIN active_items i ON i.item_id=m.item_id WHERE m.coverage='full'")
                    if row["media_id"] in bound or self._available(row)}
        result = {}
        for row in rows:
            item_id = row["item_id"]
            state, message = row["state"] or "pending", row["last_error"] or ""
            if item_id in full:
                state, message = "done", ""
            elif state == "done":
                state, message = "needs_action", "本地视频文件已移动或缺失，可以重新录制。"
            result[item_id] = {"state": state, "message": message, "attempts": row["attempt_count"] or 0,
                               "next_retry_at": row["available_at"] if state == "retry" else None}
            if state == "needs_action" and message in XHS_WAIT_REASONS:
                result[item_id]["reason"] = XHS_WAIT_REASONS[message]
        return result
