"""仅连接配置的私人收件箱。落库事务成功后才发送累计回执。"""

import hashlib
import ipaddress
import json
import sqlite3
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from apps.inbox.service import EMPTY_CHECKPOINT, extend_checkpoint
from . import library


class InboxUnavailable(Exception):
    pass


def loopback(hostname):
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def validate_endpoint(value):
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment or
            not (parsed.scheme == "https" or (parsed.scheme == "http" and loopback(parsed.hostname)))):
        raise ValueError("收件箱 URL 必须使用 HTTPS，回环地址可使用 HTTP")
    if parsed.port == 0 or any(ord(c) < 33 or c == "\\" for c in value):
        raise ValueError("收件箱地址无效")
    return value.rstrip("/")


def read_token(path):
    value = path.read_text(encoding="utf-8-sig").strip()
    if not value or any(ord(c) < 33 or ord(c) >= 127 for c in value):
        raise ValueError("令牌文件为空或格式无效")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Synchronizer:
    def __init__(self, root, inbox, token_file):
        self.root = root
        self.inbox = validate_endpoint(inbox)
        self.token_file = token_file
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.last_error = None
        self._checkpoint = (0, EMPTY_CHECKPOINT)

    def call(self, path, body=None):
        raw = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(self.inbox + path, data=raw, headers={
            "Authorization": "Bearer " + read_token(self.token_file),
            "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with build_opener(NoRedirect()).open(request, timeout=12) as response:
                if response.status == 204:
                    return {}
                result = response.read(16 * 1024 * 1024 + 1)
                if len(result) > 16 * 1024 * 1024:
                    raise InboxUnavailable("收件箱响应过大")
                return json.loads(result.decode("utf-8"))
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if status == 409:
                raise InboxUnavailable("收件箱与本机同步位置冲突，请检查双方备份")
            if status in (401, 403):
                raise InboxUnavailable("收件箱拒绝同步，请检查电脑同步令牌")
            raise InboxUnavailable("收件箱返回 HTTP {}".format(status))
        except (OSError, URLError, ValueError) as exc:
            raise InboxUnavailable("无法读取收件箱，请确认服务已启动并检查网络连接") from exc

    def local_checkpoint(self, through):
        seq, digest = self._checkpoint
        if through < seq:
            seq, digest = 0, EMPTY_CHECKPOINT
        if seq < through:
            with library.connection(self.root) as db:
                for seq, identifier, text in db.execute(
                        "SELECT source_seq,submission_id,raw_share_text FROM submissions "
                        "WHERE source_seq>? AND source_seq<=? ORDER BY source_seq", (seq, through)):
                    payload_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    digest = extend_checkpoint(digest, seq, identifier, payload_hash)
        if seq != through:
            raise InboxUnavailable("本机游标缺少对应的分享记录，请检查备份")
        self._checkpoint = (seq, digest)
        return digest

    def once(self):
        with self.lock:
            try:
                last = library.cursor(self.root)
                total = 0
                while not self.stop.is_set():
                    response = self.call("/v1/submissions?after={}&limit=50".format(last))
                    if response.get("checkpoint") != self.local_checkpoint(last):
                        raise InboxUnavailable("收件箱与本机收藏记录不匹配，请核对配对地址和双方备份")
                    acked = response["acknowledged_through"]
                    if type(acked) is not int or not 0 <= acked <= last:
                        raise InboxUnavailable("收件箱返回的确认位置无效")
                    records = response["submissions"]
                    last = library.save_page(self.root, last, records)
                    total += len(records)
                    if last > acked:
                        self.call("/v1/ack", {"through_seq": last, "checkpoint": self.local_checkpoint(last)})
                    if len(records) < 50:
                        break
                self.last_error = None
                return {"imported": total, "last_seq": last}
            except InboxUnavailable as exc:
                self.last_error = str(exc)
                raise
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                self.last_error = "同步未完成，请检查令牌文件、回执或数据库"
                raise InboxUnavailable(self.last_error) from exc

    def run(self):
        delay = 5
        while not self.stop.is_set():
            try:
                self.once()
                delay = 15
            except InboxUnavailable:
                delay = min(120, delay * 2)
            self.stop.wait(delay)
