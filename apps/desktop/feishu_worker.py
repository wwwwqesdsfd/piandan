"""Receive Feishu events using the official SDK in an isolated child process."""

import json
import logging
import os
from pathlib import Path
import re
import sys
import threading

from . import library
from .feishu import queue_message
from apps.inbox.service import MAX_TEXT_BYTES


MARKDOWN_LINK = re.compile(r"\[([^\]\n]*)\]\(\s*<?(https?://[^\s<>()]+)>?\s*\)", re.I)


def named_link(label, href):
    # Keep a human-readable title, but never use a URL in the visible label
    # as the destination of a link.
    name = label if isinstance(label, str) and not library.URL.search(label) else ""
    return " ".join((name, href)) + " "


def plain_markdown(text):
    return MARKDOWN_LINK.sub(lambda link: named_link(*link.groups()), text)


def share_text(message_type, content):
    if not isinstance(content, dict):
        return None
    if message_type == "text":
        text = content.get("text")
        return plain_markdown(text) if isinstance(text, str) else None

    # Receive events use a single document; localized posts wrap the same
    # document in a language key. Read one translation, never multiple shares.
    doc = content
    if "content" not in doc:
        doc = next((content[k] for k in ("zh_cn", "en_us", "ja_jp")
                    if isinstance(content.get(k), dict)), {})
    paragraphs = doc.get("content")
    if not isinstance(paragraphs, list):
        return None
    title = doc.get("title")
    lines = [title] if isinstance(title, str) else []
    for paragraph in paragraphs:
        if not isinstance(paragraph, list):
            return None
        chunks = []
        for node in paragraph:
            if not isinstance(node, dict):
                return None
            tag = node.get("tag")
            if tag == "a":
                href = node.get("href")
                if isinstance(href, str) and library.URL.fullmatch(href):
                    chunks.append(named_link(node.get("text"), href))
            elif tag in ("text", "md") and isinstance(node.get("text"), str):
                chunks.append(plain_markdown(node["text"]))
        lines.append("".join(chunks))
    return "\n".join(lines).strip()


def collect(event, app_id, root, owner="", diagnostic=None):
    def ignore(reason):
        if diagnostic:
            diagnostic(reason)
        return False

    header = getattr(event, "header", None)
    body = getattr(event, "event", None)
    sender = getattr(body, "sender", None)
    message = getattr(body, "message", None)
    if (getattr(header, "app_id", None) != app_id or getattr(sender, "sender_type", None) != "user"
            or getattr(message, "chat_type", None) != "p2p"):
        return ignore("callback_filtered")
    if owner and getattr(getattr(sender, "sender_id", None), "open_id", None) != owner:
        return ignore("ignored_owner")
    message_type = getattr(message, "message_type", None)
    if message_type not in ("text", "post"):
        return ignore("unsupported_type")
    message_id = getattr(message, "message_id", None)
    if not isinstance(message_id, str) or not 1 <= len(message_id) <= 256:
        return ignore("malformed")
    try:
        raw = share_text(message_type, json.loads(getattr(message, "content", None)))
        if not isinstance(raw, str) or "\0" in raw or len(raw.encode("utf-8")) > MAX_TEXT_BYTES:
            return ignore("malformed")
        if library.describe_share(raw)["platform"] == "unknown":
            return ignore("no_link")
    except (ValueError, TypeError, RecursionError):
        return ignore("malformed")
    # The SDK acknowledges a successful callback. Commit before returning, even if the inbox is offline.
    queue_message(root, app_id, message_id, raw)
    return True


def notify(code):
    print(code, flush=True)


def on_share_event(event, app_id, root, owner):
    notify("callback_received")
    if collect(event, app_id, root, owner, diagnostic=notify):
        notify("queued")


class TransportDiagnostics:
    """Count delivery stages without exposing SDK logs, headers, or payloads."""

    async def _handle_control_frame(self, frame):
        from lark_oapi.ws.const import HEADER_TYPE
        from lark_oapi.ws.enum import MessageType

        await super()._handle_control_frame(frame)
        if any(h.key == HEADER_TYPE and h.value == MessageType.PONG.value for h in frame.headers):
            notify("transport_pong")

    async def _handle_data_frame(self, frame):
        notify("transport_data")
        await super()._handle_data_frame(frame)


class DiagnosticDispatcher:
    def __init__(self, handler):
        self.handler = handler

    def _do_without_validation(self, payload):
        try:
            return self.handler._do_without_validation(payload)
        except Exception:
            # The SDK converts this exception to a 500 ACK and will arrange
            # redelivery. Never serialize the exception, which can contain text.
            notify("dispatch_failed")
            raise


def main():
    # Only our fixed status messages may be sent to the parent. SDK logs can contain connection URLs.
    logging.disable(logging.CRITICAL)
    settings = json.loads(sys.stdin.buffer.readline(32768))

    def watch_parent():
        sys.stdin.buffer.read()
        os._exit(0)

    threading.Thread(target=watch_parent, name="desktop-lifetime", daemon=True).start()
    try:
        import lark_oapi as lark
        from lark_oapi.ws.exception import ClientException
    except (ImportError, OSError):
        notify("dependency")
        return

    class ReportingClient(TransportDiagnostics, lark.ws.Client):
        # The SDK has no public callback for the first successful connection.
        async def _connect(self):
            notify("connecting")
            def handshake_timeout():
                notify("network")
                os._exit(1)

            timer = threading.Timer(90, handshake_timeout)
            timer.daemon = True
            timer.start()
            try:
                await super()._connect()
                notify("connected")
            except ClientException:
                notify("credentials")
                raise
            except Exception:
                notify("network")
                raise
            finally:
                timer.cancel()

        async def _disconnect(self):
            if self._conn is not None:
                notify("network")
            await super()._disconnect()

    root, app_id = Path(settings["root"]), settings["app_id"]

    def on_message(event):
        on_share_event(event, app_id, root, settings.get("owner_open_id", ""))

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message).build()
    client = ReportingClient(app_id, settings["app_secret"], event_handler=DiagnosticDispatcher(handler))
    try:
        client.start()
    except ClientException:
        notify("credentials")
    except Exception:
        notify("network")


if __name__ == "__main__":
    main()
