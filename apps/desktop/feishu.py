"""Desktop-only controls for the optional Feishu receiver."""

import base64
import ctypes
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from . import library
from .sync import NoRedirect, read_token, validate_endpoint


MESSAGES = {
    "disabled": "飞书收件已关闭",
    "connecting": "正在连接飞书",
    "connected": "已连接飞书，等待机器人单聊中的视频链接",
    "credentials": "飞书拒绝连接，请核对应用凭证、机器人和长连接配置",
    "network": "飞书连接中断，正在重试",
    "dependency": "飞书组件未能启动，请检查发行包中的飞书依赖",
    "storage": "无法读取本机保存的飞书配置，请重新填写凭证",
    "delivery": "分享已暂存，正在重试交给收件箱",
}

EVENT_NOTES = {
    "queued": "已接收视频分享",
    "no_link": "已收到单聊，未识别到支持的视频链接",
    "unsupported_type": "已收到单聊，请使用平台的「复制链接」并粘贴发送",
    "malformed": "已收到单聊，但无法解析分享内容",
    "ignored_owner": "收到的单聊未匹配当前绑定者",
}


def protect(data, decrypt=False):
    """Use the current Windows user's DPAPI keys. Never persist a plaintext secret."""
    if os.name != "nt":
        raise ValueError("本版飞书凭证需在 Windows 端保存")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source, target = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p)), Blob()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ValueError(MESSAGES["storage"])
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(target.data))


def init_pending(root):
    with library.connection(root) as db:
        db.execute("CREATE TABLE IF NOT EXISTS feishu_receipts (submission_id TEXT PRIMARY KEY,"
                   "raw_share_text TEXT, received_at INTEGER NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS feishu_awaiting_delivery ON feishu_receipts(received_at)"
                   " WHERE raw_share_text IS NOT NULL")


def queue_message(root, app_id, message_id, share_text):
    # The inbox retains UUID receipts even after the desktop has acknowledged the payload.
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://open.feishu.cn/{}/{}".format(app_id, message_id)))
    with library.connection(root) as db:
        db.execute("INSERT OR IGNORE INTO feishu_receipts VALUES(?,?,?)", (uid, share_text, int(time.time())))


def deliver_one(root, inbox, token_file):
    """Leave the row untouched until the configured inbox confirms the same ID."""
    with library.connection(root) as db:
        row = db.execute("SELECT * FROM feishu_receipts WHERE raw_share_text IS NOT NULL "
                         "ORDER BY received_at,rowid LIMIT 1").fetchone()
    if row is None:
        return None
    identifier = row["submission_id"]
    request = Request(inbox + "/v1/submissions", data=json.dumps({
        "submission_id": identifier, "raw_share_text": row["raw_share_text"],
    }, ensure_ascii=False).encode("utf-8"), headers={
        "Authorization": "Bearer " + read_token(token_file), "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as reply:
            if reply.status not in (200, 201) or json.loads(reply.read(4096)).get("submission_id") != identifier:
                raise ValueError("收件回执无效")
    except HTTPError as exc:
        exc.close()
        raise
    with library.connection(root) as db:
        db.execute("UPDATE feishu_receipts SET raw_share_text=NULL WHERE submission_id=?", (identifier,))
    return row["received_at"]


class FeishuReceiver:
    def __init__(self, root, inbox, token_file):
        self.root = Path(root)
        self.inbox = validate_endpoint(inbox)
        self.token_file = token_file
        self.path = self.root / "feishu-settings.json"
        self.lock = threading.RLock()
        self.change = threading.Event()
        self.stop = threading.Event()
        self.delivery = threading.Event()
        self.process = None
        self.threads = []
        self.generation = 0
        self.app_id = self.sealed = ""
        self.owner = ""
        self.enabled = False
        self.code = "disabled"
        self.delivery_failed = False
        self.last_received_at = None
        self.last_event_at = None
        self.last_event_result = ""
        self.observed = {}
        if self.path.exists():
            try:
                cfg = json.loads(self.path.read_text(encoding="utf-8"))
                self.app_id, self.sealed = cfg["app_id"], cfg["protected_secret"]
                self.owner = cfg.get("owner_open_id", "")
                self.enabled = cfg["enabled"] is True
                self.code = "connecting" if self.enabled else "disabled"
            except (ValueError, KeyError, TypeError, OSError):
                self.code = "storage"

    def start(self):
        with self.lock:
            if self.threads:
                return
            init_pending(self.root)
            with library.connection(self.root) as db:
                self.last_received_at = db.execute("SELECT MAX(received_at) FROM feishu_receipts "
                                                   "WHERE raw_share_text IS NULL").fetchone()[0]
            for task in (self._supervise, self._deliver):
                thread = threading.Thread(target=task, name="feishu-" + task.__name__, daemon=True)
                self.threads.append(thread)
                thread.start()

    def status(self):
        with self.lock:
            code = self.code
            return {"enabled": self.enabled, "configured": bool(self.app_id and self.sealed),
                    "app_id": self.app_id,
                    "state": code if code in ("disabled", "connecting", "connected") else "error",
                    "message": MESSAGES["delivery" if self.delivery_failed and code == "connected" else code],
                    "last_received_at": self.last_received_at,
                    "last_event_at": self.last_event_at, "last_event_result": self.last_event_result,
                    "connection_checks": dict(self.observed)}

    def configure(self, data):
        with self.lock:
            enabled = data.get("enabled", True)
            app_id, secret = data.get("app_id", self.app_id), data.get("app_secret", "")
            if not isinstance(app_id, str) or not isinstance(secret, str) or type(enabled) is not bool:
                raise ValueError("飞书配置格式无效")
            app_id, secret = app_id.strip(), secret.strip()
            owner = data.get("owner_open_id", self.owner if app_id == self.app_id else "")
            if not isinstance(owner, str) or (owner and not re.fullmatch(r"ou_[a-zA-Z0-9_-]{1,128}", owner)):
                raise ValueError("无法识别绑定者的飞书身份，请重新扫码绑定")
            if enabled and not self.token_file:
                raise ValueError("请先给电脑端配置收件箱的提交令牌")
            if not app_id and not secret and not enabled and not self.sealed:
                return self.status()
            if not re.fullmatch(r"cli_[a-zA-Z0-9]{4,80}", app_id):
                raise ValueError("请输入以 cli_ 开头的 App ID")
            if secret and (len(secret) > 256 or not all(33 <= ord(c) <= 126 for c in secret)):
                raise ValueError("App Secret 格式无效")
            if not secret and (not self.sealed or app_id != self.app_id):
                raise ValueError("请输入该应用的 App Secret")
            sealed = base64.b64encode(protect(secret.encode())).decode() if secret else self.sealed
            temp = self.path.with_suffix(".new")
            try:
                temp.write_text(json.dumps({"app_id": app_id, "enabled": enabled,
                                            "owner_open_id": owner,
                                            "protected_secret": sealed}), encoding="utf-8")
                os.replace(temp, self.path)
            finally:
                if temp.exists():
                    temp.unlink()
            self.app_id, self.sealed, self.enabled = app_id, sealed, enabled
            self.owner = owner
            self.observed.clear()
            self.code = "connecting" if enabled else "disabled"
            self.generation += 1
            self._interrupt()
            return self.status()

    def _interrupt(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        self.change.set()

    def close(self):
        with self.lock:
            self.stop.set()
            self.delivery.set()
            self._interrupt()
        for thread in self.threads:
            thread.join(6)

    def _deliver(self):
        while not self.stop.is_set():
            self.delivery.clear()
            try:
                accepted = deliver_one(self.root, self.inbox, self.token_file)
                with self.lock:
                    self.delivery_failed = False
                    if accepted is not None:
                        self.last_received_at = accepted
                if accepted is not None:
                    continue
                # The worker wakes us on each commit. Poll too in case it died between commit and signal.
                if not self.stop.is_set():
                    self.delivery.wait(60)
            except (OSError, ValueError, sqlite3.Error, AttributeError):
                with self.lock:
                    self.delivery_failed = True
                self.stop.wait(5)

    def _supervise(self):
        while not self.stop.is_set():
            with self.lock:
                if self.stop.is_set():
                    break
                enabled, generation = self.enabled, self.generation
                self.change.clear()
            if not enabled:
                self.change.wait()
                continue
            try:
                self._run_worker(generation)
            except (OSError, ValueError, UnicodeError):
                with self.lock:
                    if generation == self.generation:
                        self.code = "storage"
            if not self.stop.is_set():
                self.change.wait(60)

    def _run_worker(self, generation):
        with self.lock:
            if generation != self.generation or self.stop.is_set():
                return
            secret = protect(base64.b64decode(self.sealed, validate=True), decrypt=True).decode()
            process = subprocess.Popen(
                [sys.executable, "-B", "-m", "apps.desktop.feishu_worker"],
                cwd=str(Path(__file__).resolve().parents[2]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.process = process
            settings = {"app_id": self.app_id, "app_secret": secret,
                        "owner_open_id": self.owner, "root": str(self.root)}
        with process, process.stdin, process.stdout:
            try:
                process.stdin.write((json.dumps(settings) + "\n").encode())
                process.stdin.flush()
                for line in process.stdout:
                    code = line.decode("ascii", errors="ignore").strip()
                    with self.lock:
                        if generation != self.generation:
                            break
                        if code in EVENT_NOTES:
                            self.last_event_at = int(time.time())
                            self.last_event_result = EVENT_NOTES[code]
                            if code == "queued":
                                self.delivery.set()
                        elif code in ("transport_pong", "transport_data", "callback_received",
                                      "callback_filtered", "dispatch_failed"):
                            self.observed[code] = int(time.time())
                        elif code in ("connecting", "connected", "network", "credentials", "dependency"):
                            self.code = code
            finally:
                if process.poll() is None:
                    process.terminate()
                with self.lock:
                    if generation == self.generation and self.code in ("connecting", "connected"):
                        self.code = "network"
                    self.process = None
