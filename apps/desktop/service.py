"""启动仅监听本机的个人视频收藏库。运行 python -m apps.desktop.service --help。"""

import argparse
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from . import library, media, pairing
from . import catalog_metadata, media_deletion, nas_playback, playlist
from .streaming import MediaStreamMixin, play_file
from .feishu import FeishuReceiver
from .nas_sync import NasSync
from . import nas_autopublish
from .registration import Registration
from .recording import RecordingService
from .sync import InboxUnavailable, Synchronizer, read_token
from .ugreen_launcher import configured_ugreen


STATIC = Path(__file__).resolve().parent / "static"
RECORDER = STATIC.parents[1] / "recorder"
MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
        ".ico": "image/x-icon", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".woff2": "font/woff2", ".webmanifest": "application/manifest+json"}


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Handler(MediaStreamMixin, BaseHTTPRequestHandler):
    server_version = "PersonalVideoLibrary/1"

    def log_message(self, format, *args):
        # 请求路径及查询中可能带私人分享参数。
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(60)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def reply(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def guard(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.hosts:
            raise RequestError(403, "仅允许本机访问")
        origins = self.headers.get_all("Origin", [])
        if origins and origins != ["http://" + hosts[0]]:
            raise RequestError(403, "请求来源不匹配")
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "需要明确的请求长度")
        if self.command == "POST" and self.headers.get_all("X-Library-Request", []) != ["1"]:
            raise RequestError(403, "请通过本地收藏库操作")

    def length(self, maximum):
        values = self.headers.get_all("Content-Length", [])
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,12}", values[0]):
            raise RequestError(411, "缺少有效请求长度")
        length = int(values[0])
        if length > maximum:
            raise RequestError(413, "请求内容过大")
        return length

    def json_body(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "请求类型应为 application/json")
        try:
            data = json.loads(self.rfile.read(self.length(65536)))
        except (ValueError, RecursionError) as exc:
            raise RequestError(400, "请求正文应为有效的 JSON 对象") from exc
        if not isinstance(data, dict):
            raise ValueError("请求格式无效")
        return data

    def static(self, name, base=STATIC, types=MIME):
        target = (base / unquote(name)).resolve()
        if base not in target.parents or target.suffix not in types or not target.is_file():
            raise RequestError(404, "页面不存在")
        if target.suffix == ".webm":
            return self.stream_video(target)
        with target.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", types[target.suffix])
            self.send_header("Content-Length", str(size))
            self.end_headers()
            if self.command != "HEAD":
                self.copy(source, size)

    def route(self):
        self.guard()
        path = urlsplit(self.path).path
        server = self.server
        if self.command in ("GET", "HEAD"):
            if path == "/health":
                return self.reply({"ok": True, "sync_error": server.sync.last_error,
                                   "last_seq": library.cursor(server.root)})
            if path == "/api/items":
                items = catalog_metadata.decorate_items(server.root, server.recording.items(), "/api/covers/")
                return self.reply({"items": nas_playback.desktop_items(server.root, items)})
            if path == "/api/playlist":
                return self.reply(playlist.snapshot(server.root))
            if path == "/api/recording":
                return self.reply(server.recording.status())
            if path == "/api/xhs-session":
                return self.reply({**server.recording.xhs_session.status(),
                                   "waiting_count": server.recording.xhs_waiting_count()})
            if path == "/api/nas-sync":
                return self.reply(server.nas_sync.status())
            if path == "/api/feishu":
                return self.reply(server.feishu.status())
            if path == "/api/feishu/registration":
                return self.reply(server.registration.status())
            match = re.fullmatch(r"/api/nas-play/([0-9]{1,18})", path)
            if match and self.command == "GET":
                if self.headers.get_all("X-Library-Request", []) != ["1"]:
                    raise RequestError(403, "请通过电脑片单播放。")
                try:
                    url = nas_playback.playback(server.root, int(match[1]))
                except nas_playback.ShareUnavailable as exc:
                    raise RequestError(503, str(exc)) from None
                return self.reply({"url": url})
            match = re.fullmatch(r"/api/media/([0-9]{1,18})", path)
            if match:
                return play_file(self, server.root, int(match[1]))
            match = re.fullmatch(r"/api/covers/([0-9]{1,18})", path)
            if match:
                picture = catalog_metadata.cover(server.root, int(match[1]))
                if picture is None:
                    raise RequestError(404, "没有这条收藏的封面")
                mime, content = picture
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(content)
                return
            if path in ("/", "/index.html"):
                return self.static("index.html")
            if path.startswith("/static/"):
                return self.static(path[len("/static/"):])
            if path.startswith("/recorder/"):
                types = {".html": MIME[".html"], ".js": MIME[".js"], ".webm": "video/webm"}
                return self.static(path[len("/recorder/"):], RECORDER, types)
        elif self.command == "POST":
            match = re.fullmatch(r"/api/media/([0-9]{1,18})/nas-share", path)
            if match:
                data = self.json_body()
                try:
                    nas_playback.bind(server.root, int(match[1]), data.get("share_url"), data.get("code"))
                except nas_playback.ShareUnavailable as exc:
                    raise RequestError(422, str(exc)) from exc
                except ValueError:
                    raise RequestError(400, "请确认文件仍可读取，并使用当前 Windows 用户保存分享。") from None
                return self.reply({"ok": True})
            if path == "/api/playlist":
                try:
                    return self.reply(playlist.apply_change(server.root, self.json_body()))
                except playlist.PlaylistChanged as exc:
                    raise RequestError(409, str(exc)) from exc
            if path == "/api/recording":
                return self.reply(server.recording.set_enabled(self.json_body().get("enabled")))
            if path == "/api/xhs-session/open":
                self.json_body()
                return self.reply({**server.recording.xhs_session.open_login(),
                                   "waiting_count": server.recording.xhs_waiting_count()})
            if path == "/api/nas-sync/folder-share":
                data = self.json_body()
                if not nas_autopublish.status(server.root)["prepared"]:
                    raise RequestError(409, "请先设置专用的手机播放目录。")
                try:
                    nas_autopublish.configure(server.root, data.get("share_url"), data.get("code"), data.get("expires_on"))
                except nas_playback.ShareUnavailable as exc:
                    raise RequestError(422, str(exc)) from None
                server.nas_sync.wake.set()
                return self.reply({"ok": True})
            if path == "/api/nas-sync":
                data = self.json_body()
                destination = data.get("destination")
                include_existing = data.get("include_existing", False)
                if not isinstance(destination, str) or type(include_existing) is not bool:
                    raise ValueError("请提供导出目录和是否补交已有视频的设置")
                return self.reply(server.nas_sync.configure(destination, include_existing=include_existing))
            if path == "/api/feishu/registration":
                self.json_body()
                return self.reply(server.registration.begin())
            if path == "/api/feishu/registration/cancel":
                self.json_body()
                return self.reply(server.registration.cancel())
            if path == "/api/feishu":
                data = self.json_body()
                server.registration.cancel()
                return self.reply(server.feishu.configure(data))
            if path == "/api/feishu/disconnect":
                self.json_body()
                server.registration.cancel()
                return self.reply(server.feishu.configure({"enabled": False}))
            if path == "/api/sync":
                return self.reply(server.sync.once())
            if path == "/api/pairing":
                return self.reply(pairing.phone_pairing(server.sync.inbox, server.submit_token_file, server.lan,
                                                        server.phone_token_file, server.public_mobile_origin))
            if path == "/api/collection-entry":
                address = server.sync.inbox + "/mobile/index.html"
                if server.submit_token_file:
                    address += "#token=" + quote(read_token(server.submit_token_file), safe="")
                return self.reply({"url": address})
            match = re.fullmatch(r"/api/items/([0-9]{1,18})/(watch|details|import|delete|record)", path)
            if match:
                item_id = int(match[1])
                if match[2] == "record":
                    self.json_body()
                    return self.reply(server.recording.retry(item_id))
                if match[2] == "delete":
                    self.json_body()
                    return self.reply({"ok": True, **server.media_deletion.delete_item(item_id)})
                if match[2] == "watch":
                    library.update_watch(server.root, item_id, self.json_body())
                    return self.reply({"ok": True})
                if match[2] == "details":
                    library.update_details(server.root, item_id, self.json_body())
                    return self.reply({"ok": True})
                media_id = media.save_upload(server.root, item_id, unquote(self.headers.get("X-File-Name", "")),
                                             self.headers.get("X-Coverage"), self.length(media.MAX_BYTES), self.rfile)
                return self.reply({"media_id": media_id}, 201)
        raise RequestError(404, "接口不存在")

    def dispatch(self):
        try:
            self.route()
        except (ConnectionError, TimeoutError):
            return
        except RequestError as exc:
            self.reply({"error": str(exc)}, exc.status)
        except KeyError as exc:
            self.reply({"error": exc.args[0]}, 404)
        except UnicodeError:
            self.reply({"error": "请求编码无效"}, 400)
        except ValueError as exc:
            self.reply({"error": str(exc) or "请求参数无效"}, 400)
        except InboxUnavailable as exc:
            self.reply({"error": str(exc)}, 502)
        except (sqlite3.Error, OSError):
            self.reply({"error": "本机读写失败，请检查令牌文件、存储空间及目录权限"}, 500)

    do_GET = dispatch
    do_HEAD = dispatch
    do_POST = dispatch


@contextmanager
def instance_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".desktop.lock").open("a+b") as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("该收藏目录已有电脑服务正在使用") from exc
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1", choices=["localhost", "127.0.0.1"])
    parser.add_argument("--port", type=int, default=8782)
    parser.add_argument("--inbox-url", required=True)
    parser.add_argument("--sync-token-file", required=True, type=Path)
    parser.add_argument("--submit-token-file", type=Path)
    parser.add_argument("--phone-token-file", type=Path)
    parser.add_argument("--public-mobile-origin", help="HTTPS address of the mobile-only listener")
    parser.add_argument("--lan", action="store_true", help="show phone pairing addresses for a LAN-enabled local inbox")
    args = parser.parse_args()
    root = args.data_dir.resolve()
    try:
        sync = Synchronizer(root, args.inbox_url, args.sync_token_file)
        with instance_lock(root), ThreadingHTTPServer((args.host, args.port), Handler) as server:
            library.initialize(root)
            playlist.initialize(root)
            media.recover(root)
            server.root, server.sync = root, sync
            server.submit_token_file = args.submit_token_file
            server.phone_token_file = args.phone_token_file
            server.public_mobile_origin = args.public_mobile_origin
            server.feishu = FeishuReceiver(root, sync.inbox, args.submit_token_file)
            server.nas_sync = NasSync(root, launcher=configured_ugreen())
            server.recording = RecordingService(root, before_save=server.nas_sync.prepare_recording)
            server.media_deletion = media_deletion.MediaDeletion(root)
            metadata = catalog_metadata.CatalogMetadata(root)
            server.registration = Registration(server.feishu)
            server.lan = args.lan
            server.hosts = {"{}:{}".format(host, server.server_port) for host in ("127.0.0.1", "localhost")}
            if server.server_port == 80:
                server.hosts.update(["localhost", "127.0.0.1"])
            thread = threading.Thread(target=sync.run, name="inbox-sync", daemon=True)
            thread.start()
            server.feishu.start()
            server.recording.start()
            try:
                server.nas_sync.start()
                server.media_deletion.start()
                metadata.start()
                print("电脑收藏库 http://{}:{}/".format(args.host, server.server_port), flush=True)
                server.serve_forever()
            finally:
                server.recording.close()
                server.nas_sync.close()
                server.media_deletion.close()
                metadata.close()
                server.registration.cancel()
                server.feishu.close()
                sync.stop.set()
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
