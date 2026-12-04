"""Run one background save at a time, independently of the library window."""

import re
import sqlite3
import tempfile
import threading
import time
from http.client import IncompleteRead
from math import ceil
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from . import browser_capture, library, public_social, public_video
from .recording_queue import NO_PLAYER_ERROR, XHS_ACCESS_WAIT, XHS_LOGIN_WAIT, XHS_PROFILE_BUSY, RecordingQueue
from .xhs_session import EDGE_MISSING, XhsSession


NETWORK_ERROR = "网络连接中断，稍后自动重试。"
STORAGE_ERROR = "读取或写入文件失败，请检查网络和本机剩余空间。"
LEGACY_PLAYER_ERROR = "作品没有可在后台录制的播放器，可能需要登录或验证"
PLAYER_LOOKUP_TRIES = 3
BROWSER_RETRY_MESSAGES = (
    "后台浏览器无法连上来源站点，请检查网络后重试",
    "等待后台浏览器响应超时",
    "播放器上下文已改变，无法读取原作品",
    "无法启动独立后台浏览器",
    "后台浏览器中断或当前来源不可用",
    "录制超时，作品未完整播放",
    "播放器长时间没有继续播放",
    "来源播放中断",
    "浏览器编码失败",
    "播放未完整结束",
)


def source_for(job):
    url = job["source_url"] or job["original_url"]
    if url and library.recognized_url(url):
        return url
    raw = job["raw_share_text"] or ""
    links = {match.group().rstrip(".,;!?)]}）") for match in library.URL.finditer(raw)}
    if len(links) == 1:
        direct = links.pop()
        parts = urlsplit(direct)
        if (parts.scheme == "https" and parts.hostname and parts.username is None and parts.port in (None,443)
                and parts.path.lower().endswith((".mp4", ".webm"))):
            return direct
    raise ValueError("请在收藏详情补充这条作品的完整链接。")


def save_public(job, url, workdir, cancelled):
    if job["platform"] == "bilibili":
        part = public_video.bili_part(url)
        if part:
            return public_video.save_bili(part, workdir, cancelled)
    if job["platform"] in ("douyin", "xiaohongshu"):
        return public_social.try_save(job, url, workdir, cancelled)
    return None


def player_url(job, url):
    if job["platform"] == "bilibili":
        part = public_video.bili_part(url)
        if part:
            return public_video.bili_player(part)
    if job["platform"] == "douyin":
        return public_social.player_url(url) or url
    return url


class RecordingService:
    def __init__(self, root, *, engine=None, archive=None, ready=None, before_save=None):
        self.root = Path(root)
        self.queue = RecordingQueue(root)
        self.engine = engine or browser_capture.capture
        self.archive = archive or save_public
        self.ready = ready or browser_capture.available
        self.before_save = before_save
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.xhs_session = XhsSession(self.root, on_ready=self.xhs_login_completed)

    def xhs_login_completed(self):
        self.queue.xhs_login_completed(self.xhs_session.ready_id())
        self.wake.set()

    def xhs_waiting_count(self):
        return self.queue.xhs_waiting_count()

    def status(self):
        return {"enabled": self.queue.enabled(), "available": True,
                "browser_available": self.ready(), "message": "后台保存服务已就绪"}

    def set_enabled(self, enabled):
        self.queue.set_enabled(enabled)
        self.wake.set()
        return self.status()

    def retry(self, item_id):
        self.queue.retry(item_id)
        self.wake.set()
        return {"ok": True}

    def items(self):
        states = self.queue.statuses()
        items = library.list_items(self.root)
        for item in items:
            if item["item_id"] in states:
                item["recording"] = states[item["item_id"]]
        return items

    def start(self):
        self.queue.recover((NETWORK_ERROR, STORAGE_ERROR, LEGACY_PLAYER_ERROR, *BROWSER_RETRY_MESSAGES))
        # Recover a confirmed login if the service stopped between browser shutdown and its callback.
        self.xhs_login_completed()
        self.thread = threading.Thread(target=self._loop, name="background-recording", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.xhs_session.close()
        if self.thread:
            self.thread.join(timeout=6)

    def _loop(self):
        from . import nas_relocation
        check_moves = True
        recover = False
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if check_moves:
                    # Repair before claiming jobs, without stalling HTTP startup to hash large files.
                    nas_relocation.reconcile(self.root, self.stop.is_set)
                    check_moves = False
                if recover:
                    self.queue.recover()
                    recover = False
                if self.run_one():
                    continue
            except (OSError, sqlite3.Error):
                # If even writing the retry state failed, reclaim the abandoned lease.
                recover = True
            self.wake.wait(5)

    def _failure(self, job, state, message):
        if not self.stop.is_set():
            self.queue.finish(job, state, message)

    def _wait_for_xhs_login(self, job):
        if not self.stop.is_set() and self.queue.wait_for_xhs_session(job, XHS_LOGIN_WAIT):
            self.xhs_session.require_login(expected_id=job["xhs_login_id"])

    def _capture(self, job, url, workdir, cancelled):
        self.queue.set_running_message(job, "正在打开播放器，准备后台录制。")
        if self.engine is not browser_capture.capture:
            return self.engine(url, workdir, cancelled)

        try:
            preferred = player_url(job, url)
        except (OSError, ValueError, KeyError):
            preferred = url
        recording = False

        def started(duration):
            nonlocal recording
            recording = True
            minutes, seconds = divmod(ceil(duration), 60)
            length = f"{minutes} 分 {seconds} 秒" if minutes else f"{seconds} 秒"
            self.queue.set_running_message(job, f"正在按原速录制，原视频约 {length}。")

        for target in dict.fromkeys((preferred, url)):
            if cancelled():
                return None
            try:
                if job["platform"] == "xiaohongshu":
                    return self.engine(target, workdir, cancelled, progress=started, xhs_root=self.root)
                return self.engine(target, workdir, cancelled, progress=started)
            except (RuntimeError, OSError) as exc:
                can_fallback = (isinstance(exc, (browser_capture.PlayerUnavailable, URLError, TimeoutError, ConnectionError))
                                or str(exc) in BROWSER_RETRY_MESSAGES)
                if target == url or recording or not can_fallback:
                    raise

    def run_one(self):
        job = self.queue.claim()
        if job is None:
            return False
        next_check = 0
        obsolete = False
        public_login_page = False

        def cancelled():
            nonlocal next_check, obsolete
            if self.stop.is_set():
                return True
            if not obsolete and time.monotonic() >= next_check:
                obsolete = not self.queue.is_current(job)
                next_check = time.monotonic() + 2
            return obsolete

        try:
            url = source_for(job)
            if self.before_save is not None and not cancelled():
                self.queue.set_running_message(job, "正在确认绿联客户端已运行。")
                try:
                    self.before_save()
                except OSError as exc:
                    detail = str(exc) or "暂时无法启动绿联客户端。"
                    self._failure(job, "retry", f"等待绿联客户端，稍后自动重试。{detail}")
                    return True
            if cancelled():
                return True
            with tempfile.TemporaryDirectory(prefix="record-work-") as folder:
                workdir = Path(folder)
                self.queue.set_running_message(job, "正在检查是否有可直接保存的资源。")
                try:
                    result = self.archive(job, url, workdir, cancelled)
                except public_social.XhsPublicLoginPage:
                    public_login_page = True
                    result = None
                except (OSError, ValueError, KeyError, TypeError, IncompleteRead):
                    # A public player can change its rendition or stop serving a single-file MP4.
                    result = None
                if result is None and not cancelled():
                    if not self.ready():
                        if job["platform"] == "xiaohongshu":
                            if not browser_capture.browser_path(edge_only=True):
                                raise RuntimeError(EDGE_MISSING)
                            raise RuntimeError("请使用带浏览器连接组件的片单桌面版，才能在 Edge 中录制小红书。")
                        raise RuntimeError("此作品需要浏览器录制，请使用带 Chrome 或 Edge 的片单桌面版。")
                    result = self._capture(job, url, workdir, cancelled)
                if result is not None and not cancelled():
                    self.queue.set_running_message(job, "正在校验并保存视频文件。")
                    self.queue.publish(job, result)
        except browser_capture.XhsAccessRestricted:
            if not self.stop.is_set():
                self.queue.wait_for_xhs_session(job, XHS_ACCESS_WAIT)
        except browser_capture.XhsLoginRequired:
            self._wait_for_xhs_login(job)
        except browser_capture.XhsProfileBusy:
            self._failure(job, "retry", XHS_PROFILE_BUSY)
        except browser_capture.PlayerUnavailable as exc:
            if public_login_page and str(exc) == NO_PLAYER_ERROR and not self.xhs_session.ready_id():
                self._wait_for_xhs_login(job)
            else:
                state = "retry" if job["attempt_count"] < PLAYER_LOOKUP_TRIES else "needs_action"
                self._failure(job, state, str(exc))
        except HTTPError as exc:
            if exc.code in (408, 429) or 500 <= exc.code < 600:
                self._failure(job, "retry", "来源站点暂时无法提供视频，稍后自动重试。")
            else:
                self._failure(job, "needs_action", "来源站点拒绝访问或作品已不可用，请核对原链接。")
        except (URLError, TimeoutError, ConnectionError, IncompleteRead):
            self._failure(job, "retry", NETWORK_ERROR)
        except (ValueError, RuntimeError) as exc:
            message = re.sub(r"https?://\S+", "作品页面", str(exc))[:220]
            if "cross-origin" in message or "tainted" in message:
                message = "当前播放器限制读取音画，可在原作页面查看。"
            state = "retry" if message in BROWSER_RETRY_MESSAGES else "needs_action"
            self._failure(job, state, message or "此作品未提供可保存的完整音画。")
        except (OSError, sqlite3.OperationalError):
            self._failure(job, "retry", STORAGE_ERROR)
        except Exception:
            self._failure(job, "failed", "后台保存中断，可在收藏详情重新录制。")
        finally:
            if self.stop.is_set():
                self.queue.release(job)
        return True
