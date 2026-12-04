"""通过本机接口把手机与私人收件箱配对。二维码在当前进程内生成。"""

import base64
import ctypes
import ipaddress
import os
import socket
import struct
import zlib
from pathlib import Path
from urllib.parse import quote, urlsplit

from .sync import loopback, read_token
from apps.inbox import public_mobile
from .third_party.reportlab_qr.qrencoder import QR8bitByte, QRCode, QRErrorCorrectLevel


def windows_addresses():
    # Only the stable initial members of IP_ADAPTER_ADDRESSES and
    # IP_ADAPTER_UNICAST_ADDRESS are needed to label active IPv4 interfaces.
    class SocketAddress(ctypes.Structure):
        _fields_ = [("address", ctypes.c_void_p), ("length", ctypes.c_int)]

    class Unicast(ctypes.Structure):
        pass

    Unicast._fields_ = [("header", ctypes.c_uint64), ("next", ctypes.POINTER(Unicast)),
                        ("socket", SocketAddress)]

    class Adapter(ctypes.Structure):
        pass

    Adapter._fields_ = [
        ("header", ctypes.c_uint64), ("next", ctypes.POINTER(Adapter)),
        ("name", ctypes.c_char_p), ("unicast", ctypes.POINTER(Unicast)),
        ("anycast", ctypes.c_void_p), ("multicast", ctypes.c_void_p), ("dns", ctypes.c_void_p),
        ("suffix", ctypes.c_wchar_p), ("description", ctypes.c_wchar_p), ("friendly", ctypes.c_wchar_p),
        ("mac", ctypes.c_ubyte * 8), ("mac_length", ctypes.c_uint32), ("flags", ctypes.c_uint32),
        ("mtu", ctypes.c_uint32), ("kind", ctypes.c_uint32), ("status", ctypes.c_uint32)]
    get_adapters = ctypes.windll.iphlpapi.GetAdaptersAddresses
    get_adapters.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_uint32)]
    get_adapters.restype = ctypes.c_uint32
    size = ctypes.c_uint32(16384)
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value)
        result = get_adapters(socket.AF_INET, 0, None, buf, ctypes.byref(size))
        if result != 111:  # ERROR_BUFFER_OVERFLOW
            break
    if result:
        raise OSError(result, "网卡地址读取失败")
    rows = []
    adapter = ctypes.cast(buf, ctypes.POINTER(Adapter))
    while adapter:
        current = adapter.contents
        if current.status == 1 and current.kind != 24:  # OperStatusUp, exclude loopback
            unicast = current.unicast
            while unicast:
                address = unicast.contents.socket
                if address.address and address.length >= 16:
                    sockaddr = ctypes.string_at(address.address, 16)
                    if int.from_bytes(sockaddr[:2], "little") == socket.AF_INET:
                        rank = {71: 0, 6: 1}.get(current.kind, 2)
                        rows.append((rank, current.friendly or "本机网卡", socket.inet_ntoa(sockaddr[4:8])))
                unicast = unicast.contents.next
        adapter = current.next
    return rows


def lan_addresses():
    rows = []
    if os.name == "nt":
        try:
            rows = windows_addresses()
        except (OSError, AttributeError):
            pass
    if not rows:
        try:
            rows = [(2, "本机网络", addr[4][0]) for addr in socket.getaddrinfo(socket.gethostname(), 0, socket.AF_INET)]
        except OSError:
            return []
    addresses = {}
    for _, label, host in sorted(rows):
        ip = ipaddress.IPv4Address(host)
        if not (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved):
            addresses.setdefault(host, label)
    return list(addresses.items())


def qr_png(url):
    raw = url.encode("utf-8")
    if len(raw) > 1024:
        return None
    code = QRCode(None, QRErrorCorrectLevel.M)
    code.addData(QR8bitByte(raw))
    code.make()
    # Four white modules form the quiet zone. Integer scaling keeps edges crisp.
    scale = 5
    width = (code.moduleCount + 8) * scale
    padded = [None] * 4 + code.modules + [None] * 4
    pixels = bytearray()
    for row in padded:
        line = bytearray([255]) * width
        if row is not None:
            for col, dark in enumerate(row):
                if dark:
                    start = (4 + col) * scale
                    line[start:start + scale] = bytes(scale)
        pixels.extend((b"\0" + line) * scale)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, width, 8, 0, 0, 0, 0)) +
           chunk(b"IDAT", zlib.compress(bytes(pixels))) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def phone_pairing(inbox, token_file, lan, phone_token_file=None, public_origin=None):
    parsed = urlsplit(inbox)
    if loopback(parsed.hostname):
        if not lan and not public_origin:
            return {"mode": "local", "entries": [], "message": "先运行“停止收藏库.cmd”，再运行“启动局域网.cmd”。"}
        candidates = ([(label, "http://{}:{}".format(host, parsed.port or 80))
                       for host, label in lan_addresses()] if lan else [])
        mode = "lan"
    else:
        candidates = [("私人收件箱", inbox)]
        mode = "remote"
    has_public = bool(public_origin and phone_token_file and mode == "lan")
    if not candidates and not has_public:
        return {"mode": mode, "entries": [], "message": "没有找到可用的局域网地址。连接 Wi-Fi 或网线后刷新。"}
    if token_file is None:
        return {"mode": mode, "entries": [], "message": "启动时通过 --submit-token-file 指定该收件箱的手机提交令牌文件。"}
    token = read_token(token_file)
    library_key = read_token(phone_token_file) if phone_token_file and mode == "lan" else None
    entries = []
    if has_public:
        base = public_mobile.validate_origin(public_origin)
        pairing_code = public_mobile.issue_pairing(Path(phone_token_file).parent / "inbox.sqlite")
        url = base + "/mobile/#library=" + pairing_code
        entries.append({"label": "手机公网 · NAS 播放", "network": "public", "address": base,
                        "url": url, "qr": qr_png(url)})
    for label, base in candidates:
        # Rescanning after the browser compatibility update loads a fresh document.
        page = "/mobile/?pair=2" if library_key else "/mobile/index.html"
        url = base + page + "#token=" + quote(token, safe="")
        if library_key:
            url += "&library=" + quote(library_key, safe="")
        if "tailscale" in label.lower():
            label = "Tailscale · 手机流量或外部 Wi-Fi"
        entries.append({"label": label, "address": base, "url": url, "qr": qr_png(url)})
    return {"mode": mode, "library": bool(library_key), "entries": entries}
