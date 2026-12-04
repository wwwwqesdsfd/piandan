"""Bind a personal Feishu inbox after the owner confirms in the Feishu app."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from .pairing import qr_png


def registration_worker():
    def output(data):
        sys.stdout.buffer.write(json.dumps(data, ensure_ascii=True).encode("ascii") + b"\n")
        sys.stdout.buffer.flush()

    async def register():
        # The SDK's WebSocket module expects an active event loop upon import.
        from lark_oapi import aregister_app

        def show_code(info):
            output({"url": info["url"], "expires_in": info["expire_in"]})

        return await aregister_app(
            on_qr_code=show_code, source="personal-video-library",
            app_preset={"name": "片单助手", "desc": "把私聊发送的视频链接收进个人片单"},
            addons={"preset": False, "scopes": {"tenant": ["im:message.p2p_msg:readonly"]},
                    "events": {"items": {"tenant": ["im.message.receive_v1"]}}},
        )

    try:
        result = asyncio.run(register())
        owner = (result.get("user_info") or {}).get("open_id")
        if not owner:
            output({"error": "飞书未返回扫码人的身份。请使用下方手动配置，并将应用可用范围设为自己。"})
        else:
            output({"app_id": result["client_id"], "app_secret": result["client_secret"],
                    "owner_open_id": owner})
    except Exception as exc:
        messages = {"AppAccessDeniedError": "此次绑定已在飞书取消。",
                    "AppExpiredError": "二维码已过期，请重新获取。",
                    "ModuleNotFoundError": "缺少飞书连接组件，请使用包含该组件的片单发行版。"}
        output({"error": messages.get(type(exc).__name__, "飞书绑定未完成，请检查网络后重试，或使用手动配置。")})


class Registration:
    def __init__(self, receiver):
        self.receiver = receiver
        self.lock = threading.RLock()
        self.process = None
        self.view = {"state": "idle", "message": ""}

    def status(self):
        with self.lock:
            return self.view.copy()

    def begin(self):
        with self.lock:
            if self.receiver.status()["configured"]:
                raise ValueError("已配置飞书应用，可直接启用或手动更新。")
            if self.process is not None:
                return self.status()
            try:
                child = subprocess.Popen([sys.executable, "-B", "-m", "apps.desktop.registration"],
                                         cwd=str(Path(__file__).resolve().parents[2]), stdout=subprocess.PIPE,
                                         stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError:
                raise ValueError("无法启动飞书连接组件。") from None
            self.process = child
            self.view = {"state": "loading", "message": "正在向飞书获取绑定码…"}
            threading.Thread(target=self._listen, args=(child,), daemon=True).start()
            return self.status()

    def _listen(self, child):
        try:
            with child.stdout, child.stdin:
                for line in child.stdout:
                    event = json.loads(line)
                    with self.lock:
                        if self.process is not child:
                            return
                        if "url" in event:
                            url = event["url"]
                            parsed = urlsplit(url)
                            if (parsed.scheme != "https" or parsed.username is not None or
                                    parsed.port not in (None, 443) or not parsed.hostname or
                                    not any(parsed.hostname == domain or parsed.hostname.endswith("." + domain)
                                            for domain in ("feishu.cn", "larksuite.com"))):
                                raise ValueError("验证地址无效")
                            self.view = {"state": "waiting", "message": "用手机飞书扫码，确认创建片单助手。",
                                         "url": url, "qr": qr_png(url),
                                         "expires_at": int(time.time()) + int(event["expires_in"])}
                        elif "app_secret" in event:
                            self.receiver.configure(event)
                            self.view = {"state": "done", "message": "已绑定，正在连接飞书。"}
                            return
                        elif "error" in event:
                            self.view = {"state": "error", "message": event["error"]}
                            return
        except (OSError, ValueError, TypeError, KeyError):
            pass
        finally:
            if child.poll() is None:
                try:
                    child.terminate()
                except ProcessLookupError:
                    pass
            child.wait()
            with self.lock:
                if self.process is child:
                    self.process = None
                    if self.view["state"] in ("loading", "waiting"):
                        self.view = {"state": "error", "message": "绑定未完成，请重新获取二维码或手动连接。"}

    def cancel(self):
        with self.lock:
            child, self.process = self.process, None
            self.view = {"state": "idle", "message": ""}
            if child is not None and child.poll() is None:
                try:
                    child.terminate()
                except ProcessLookupError:
                    pass
            return self.status()


if __name__ == "__main__":
    # The command-line launcher can stop the service without a graceful Python
    # shutdown. Its pipe closing also ends any outstanding device flow.
    import os

    def watch_desktop():
        sys.stdin.buffer.read()
        os._exit(0)

    threading.Thread(target=watch_desktop, daemon=True).start()
    registration_worker()
