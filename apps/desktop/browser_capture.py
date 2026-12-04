"""Record an isolated browser player's media tracks. The browser can only reach public HTTPS."""

import base64
from functools import lru_cache
import http.client
import inspect
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import shutil
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from . import public_social, public_video, xhs_session
from .xhs_session import XhsAccessRestricted, XhsLoginRequired, XhsProfileBusy


class PlayerUnavailable(RuntimeError):
    """The public playback page did not expose an unambiguous player."""


def browser_path(*, edge_only=False):
    edge = "Microsoft/Edge/Application/msedge.exe"
    vendors = (edge,) if edge_only else ("Google/Chrome/Application/chrome.exe", edge)
    for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        path = os.environ.get(root)
        if path:
            for vendor in vendors:
                binary = Path(path) / vendor
                if binary.is_file():
                    return str(binary)
    if edge_only:
        return shutil.which("microsoft-edge")
    return shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("microsoft-edge")


def available(*, edge_only=False):
    try:
        from websockets.sync.client import connect
    except ImportError:
        return False
    return bool(browser_path(edge_only=edge_only) and connect)


@lru_cache(maxsize=256)
def _resolve_public_dns(host, epoch):
    # Some Windows VPNs (e.g. Clash) replace all public A records with benchmark addresses.
    # For those names only, obtain actual A records over verified TLS to a fixed public resolver.
    connection = http.client.HTTPSConnection("1.1.1.1",443,timeout=5)
    try:
        connection.request("GET","/dns-query?type=A&name=" + host,headers={"Accept":"application/dns-json"})
        response = connection.getresponse()
        if response.status != 200:
            return ()
        reply = json.loads(response.read(16384))
        return tuple(entry["data"] for entry in reply.get("Answer",[]) if entry.get("type") == 1)
    finally:
        connection.close()


def _public_destination(host):
    # Dial the validated IP itself. A DNS change between validation and dialing must not redirect us.
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) or "." not in host:
        return []
    host = host.lower().rstrip(".")
    if host.endswith((".local",".localhost",".internal",".lan",".home.arpa")):
        return []
    addresses = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    ips = [entry[4][0] for entry in addresses]
    if (not re.fullmatch(r"[\d.]+",host) and ips and
            all(ipaddress.ip_address(ip) in ipaddress.ip_network("198.18.0.0/15") for ip in ips)):
        ips = _resolve_public_dns(host, int(time.monotonic()//60))
    targets = []
    for addr in ips:
        ip = ipaddress.ip_address(addr)
        if ip.version != 4 or not ip.is_global or ip.is_multicast or ip.is_reserved:
            return []
        target = (str(ip),443)
        if target not in targets:
            targets.append(target)
    return targets


def _system_proxy():
    if os.name != "nt":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            if not winreg.QueryValueEx(key,"ProxyEnable")[0]:
                return None
            spec = winreg.QueryValueEx(key,"ProxyServer")[0]
        entries = dict(re.findall(r"(https?)=([^;]+)",spec))
        value = entries.get("https",entries.get("http","")) if entries else spec
        proxy = urlsplit(value if "://" in value else "http://" + value)
        if proxy.scheme == "http" and proxy.hostname in ("127.0.0.1","localhost") and proxy.port and not proxy.username:
            return ("127.0.0.1",proxy.port)
    except (ValueError,OSError):
        pass
    return None


_DOUYIN_PLAYER_CDNS = ("douyinvod.com","v5-dy-ov-experiment.zjcdn.com")
_PLATFORM_SERVICES = _DOUYIN_PLAYER_CDNS + ("douyin.com","iesdouyin.com","douyinpic.com","douyincdn.com",
                      "byteimg.com","byted-static.com","douyinstatic.com","pstatp.com","snssdk.com","zijieapi.com",
                      "bilibili.com","b23.tv","bilivideo.com","bilivideo.cn","hdslb.com","biliapi.net",
                      "xiaohongshu.com","xhslink.com","xhslink.cn","xhscdn.com")


def _connect_upstream(host, local_proxy, trusted_domains=_PLATFORM_SERVICES):
    targets = _public_destination(host)
    if not targets:
        return None
    # Let the user's Windows proxy choose the proper CDN region for recognized platform services.
    # The only local endpoint we ever dial is this OS-configured proxy. The outer page cannot pick it.
    if local_proxy and any(host == d or host.endswith("." + d) for d in trusted_domains):
        upstream = None
        try:
            upstream = socket.create_connection(local_proxy, timeout=7)
            upstream.sendall(("CONNECT " + host + ":443 HTTP/1.1\r\nHost: " + host + ":443\r\n\r\n").encode("ascii"))
            answer = b""
            while not answer.endswith(b"\r\n\r\n") and len(answer) < 8192:
                chunk = upstream.recv(1024)
                if not chunk:
                    break
                answer += chunk
            if re.match(br"HTTP/1\.[01] 200 ",answer) and answer.endswith(b"\r\n\r\n"):
                connected, upstream = upstream,None
                return connected
        except OSError:
            pass
        finally:
            if upstream is not None:
                upstream.close()
    for target in targets:
        try:
            return socket.create_connection(target, timeout=5)
        except OSError:
            continue
    return None


class _Tunnel(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(8)
        try:
            request = self.rfile.readline(1024).decode("ascii").strip().split()
            if len(request) != 3 or request[0] != "CONNECT":
                return
            host, sep, port = request[1].rpartition(":")
            if not sep or port != "443":
                return
            for _ in range(48):
                if self.rfile.readline(4097) == b"\r\n":
                    break
            else:
                return
            domains = self.server.only_domains
            if domains and not any(host == domain or host.endswith("." + domain) for domain in domains):
                return
            upstream = _connect_upstream(host, self.server.local_proxy, domains or _PLATFORM_SERVICES)
            if upstream is None:
                return
            with upstream:
                self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                peers = [upstream, self.connection]
                for peer in peers:
                    peer.settimeout(10)
                while not self.server.closing.is_set():
                    ready, _, _ = select.select(peers, [], [], 1)
                    for source in ready:
                        chunk = source.recv(65536)
                        if not chunk:
                            return
                        (self.connection if source is upstream else upstream).sendall(chunk)
        except (UnicodeError, OSError, ValueError, http.client.HTTPException):
            return


class _Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 64


@contextmanager
def _public_proxy(only_domains=()):
    with _Proxy(("127.0.0.1", 0), _Tunnel) as server:
        server.local_proxy = _system_proxy()
        server.only_domains = only_domains
        server.closing = threading.Event()
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.closing.set()
            server.shutdown()
            thread.join()


def _cancel(check):
    if check():
        raise RuntimeError("录制已停止")


class _Session:
    def __init__(self, socket_, cancelled):
        self.socket = socket_
        self.cancelled = cancelled
        self.seq = 0
        self.target = None
        self.on_event = None

    def call(self, method, params=None, browser=False, timeout=8):
        self.seq += 1
        seq = self.seq
        msg = {"id": seq, "method": method, "params": params or {}}
        if self.target and not browser:
            msg["sessionId"] = self.target
        self.socket.send(json.dumps(msg))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _cancel(self.cancelled)
            try:
                packet = json.loads(self.socket.recv(timeout=0.5))
            except TimeoutError:
                continue
            if self.on_event and "method" in packet:
                self.on_event(packet)
            if packet.get("id") == seq:
                if "error" in packet:
                    raise RuntimeError("播放器上下文已改变，无法读取原作品")
                return packet.get("result", {})
        raise RuntimeError("等待后台浏览器响应超时")

    def evaluate(self, code, context):
        result = self.call("Runtime.evaluate", {"expression": code, "contextId": context,
                           "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in result:
            raise RuntimeError("无法读取该播放器的音视频数据")
        return result["result"].get("value")


@contextmanager
def _browser(directory, cancelled, only_domains=(), *, user_profile=None, interactive=False, edge_only=False):
    binary = browser_path(edge_only=edge_only)
    if not binary:
        raise RuntimeError(xhs_session.EDGE_MISSING if edge_only else "未找到桌面版 Chrome 或 Edge")
    try:
        from websockets.sync.client import connect
    except ImportError:
        raise RuntimeError("当前运行环境缺少片单自带的浏览器连接组件") from None
    with tempfile.TemporaryDirectory(dir=str(directory),prefix="browser-") as scratch, _public_proxy(only_domains) as proxy:
        profile = Path(user_profile or scratch)
        port_file = profile / "DevToolsActivePort"
        # Persistent profiles retain this file after a clean shutdown. Only attach to the
        # newly launched process, never a stale or still-running browser endpoint.
        previous = port_file.read_bytes() if port_file.is_file() else b""
        command = [binary, "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                   "--user-data-dir=" + str(profile), "--proxy-server=http://127.0.0.1:" + str(proxy),
                   "--proxy-bypass-list=<-loopback>", "--disable-quic",
                   "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--mute-audio",
                   "--window-size=1280,800", "--autoplay-policy=no-user-gesture-required",
                   "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
                   "--disable-extensions", "--disable-sync", "--disable-component-update",
                   "--disable-background-timer-throttling", "--disable-renderer-backgrounding", "about:blank"]
        if not interactive:
            command.insert(1, "--headless")
        windows_edge = edge_only and os.name == "nt"
        if windows_edge:
            # Edge normally re-execs itself with this flag on Windows. Launch the
            # final browser directly so profile shutdown can be awaited reliably.
            command.insert(1, "--edge-skip-compat-layer-relaunch")
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch)
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        sock = None
        owner_handle = None
        try:
            end = time.monotonic() + 15
            while time.monotonic() < end and (proc.poll() is None or windows_edge):
                _cancel(cancelled)
                try:
                    endpoint = port_file.read_bytes()
                    if endpoint == previous:
                        raise ValueError
                    port, path = endpoint.decode("ascii").splitlines()[:2]
                    if not port.isdecimal() or not re.fullmatch(r"/devtools/browser/[a-f0-9-]+", path):
                        raise ValueError
                    proxy_option = {"proxy":None} if "proxy" in inspect.signature(connect).parameters else {}
                    sock = connect("ws://127.0.0.1:" + port + path, compression=None, open_timeout=2, close_timeout=1,
                                   max_size=16 * 1024 * 1024, **proxy_option)
                    break
                except (OSError, ValueError):
                    time.sleep(0.1)
            if sock is None:
                raise RuntimeError("无法启动独立后台浏览器")
            cdp = _Session(sock, cancelled)
            if windows_edge:
                # Older Edge launchers may still hand off. Pin the exact process
                # advertised by our fresh, profile-specific DevTools endpoint.
                import _winapi
                processes = cdp.call("SystemInfo.getProcessInfo", browser=True)["processInfo"]
                owner = next(entry["id"] for entry in processes if entry["type"] == "browser")
                if owner != proc.pid:
                    owner_handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 1, False, owner)
            target = None
            if interactive:
                pages = cdp.call("Target.getTargets")["targetInfos"]
                target = next((page["targetId"] for page in pages
                               if page["type"] == "page" and page["url"] == "about:blank"), None)
            if not target:
                target = cdp.call("Target.createTarget", {"url":"about:blank"})["targetId"]
            cdp.target = cdp.call("Target.attachToTarget", {"targetId":target,"flatten":True})["sessionId"]
            cdp.call("Page.enable")
            cdp.call("Browser.setDownloadBehavior", {"behavior":"deny"}, browser=True)
            if interactive:
                cdp.call("Target.activateTarget", {"targetId":target}, browser=True)
            yield cdp
        finally:
            if sock is not None:
                try:
                    sock.send(json.dumps({"id":900000000,"method":"Browser.close"}))
                except Exception:
                    pass
                sock.close()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=6)
                if interactive:
                    raise RuntimeError("片单专用 Edge 未能正常关闭，请重新连接小红书账号。")
            finally:
                if owner_handle is not None:
                    try:
                        if _winapi.WaitForSingleObject(owner_handle, 6000) == _winapi.WAIT_TIMEOUT:
                            _winapi.TerminateProcess(owner_handle, 1)
                            _winapi.WaitForSingleObject(owner_handle, 6000)
                            if interactive:
                                raise RuntimeError("片单专用 Edge 未能正常关闭，请重新连接小红书账号。")
                    finally:
                        _winapi.CloseHandle(owner_handle)


_PLATFORMS = {"bili": ("bilibili.com", "b23.tv"), "douyin": ("douyin.com", "iesdouyin.com"),
              "xhs": ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "xhs.cn")}


def _platform(host):
    for key, domains in _PLATFORMS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return key
    return None


def _work_page(url, platform):
    parts = urlsplit(url)
    if parts.scheme != "https" or _platform(parts.hostname or "") != platform:
        return False
    if platform == "bili":
        return bool(re.fullmatch(r"/video/(BV[0-9A-Za-z]+|av\d+)/?", parts.path) or
                    (parts.hostname == "player.bilibili.com" and parts.path == "/player.html" and
                     (re.fullmatch(r"BV[0-9A-Za-z]+", parse_qs(parts.query).get("bvid", [""])[0]) or
                      parse_qs(parts.query).get("aid", [""])[0].isdigit())))
    if platform == "douyin":
        return bool(re.fullmatch(r"/(?:share/)?video/\d+/?", parts.path) or
                    (parts.hostname == "open.douyin.com" and parts.path == "/player/video" and
                     parse_qs(parts.query).get("vid", [""])[0].isdigit()))
    return bool(re.fullmatch(r"/(?:explore|discovery/item)/[a-fA-F0-9]{16,32}/?", parts.path))


def _frame_id(cdp, frame):
    return cdp.call("Page.createIsolatedWorld", {"frameId":frame["id"],"worldName":"pvl-recorder"})["executionContextId"]


def _work_id(url, platform):
    if not platform or not _work_page(url,platform):
        return None
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if parts.path == "/player.html":
        return query.get("bvid", ["av" + query.get("aid", [""])[0]])[0]
    if parts.hostname == "open.douyin.com":
        return query["vid"][0]
    return parts.path.rstrip("/").rsplit("/",1)[-1]


def _work_identity(url, platform):
    work = _work_id(url, platform)
    if work is None:
        return None
    # Different parts of the same Bilibili work are different videos.
    part = None
    if platform == "bili":
        part = parse_qs(urlsplit(url).query).get("p", ["1"])[0]
        if re.fullmatch(r"[0-9]{1,6}", part):
            part = int(part)
    return work, part


def _work_frames(tree, platform, identity):
    for child in tree.get("childFrames", ()):
        frame = child["frame"]
        if _work_identity(frame["url"], platform) == identity:
            yield frame
            yield from _work_frames(child, platform, identity)


def _requires_login(url, platform):
    parts = urlsplit(url)
    return (parts.scheme == "https" and bool(platform) and _platform(parts.hostname or "") == platform
            and parts.path.rstrip("/") in ("/login", "/web/login", "/passport/login"))


def _record(cdp, url, directory, platform, *, fixture=False, progress=None):
    script = Path(__file__).with_name("player_capture.js").read_text(encoding="utf-8")
    for attempt in range(3):
        navigation = cdp.call("Page.navigate", {"url":url}, timeout=35)
        if navigation.get("errorText") in (None,"","net::ERR_ABORTED"):
            break
        _cancel(cdp.cancelled)
        if attempt == 2:
            raise RuntimeError("后台浏览器无法连上来源站点，请检查网络后重试")
        time.sleep(0.4)
    end = time.monotonic() + 45
    expected_id = _work_identity(url, platform)
    inspected = False
    login_since = None
    problem = "后台浏览器未找到这条作品的播放器"
    while time.monotonic() < end:
        _cancel(cdp.cancelled)
        frames = cdp.call("Page.getFrameTree")["frameTree"]
        root = frames["frame"]
        if platform == "xhs" and xhs_session.is_official_page(root["url"]):
            try:
                context = _frame_id(cdp, root)
                gate = cdp.evaluate(xhs_session.PAGE_GATE, context)
            except RuntimeError:
                gate = ""  # Navigation can replace this frame during inspection.
            if gate == "network-risk":
                raise XhsAccessRestricted()
            if gate == "login":
                raise XhsLoginRequired()
            if public_social.xhs_login_page(root["url"]):
                if login_since is None:
                    login_since = time.monotonic()
                elif time.monotonic() - login_since >= 12:
                    raise XhsLoginRequired()
            else:
                login_since = None
        elif _requires_login(root["url"], platform):
            raise RuntimeError("来源站点要求先登录才能播放")
        root_id = _work_identity(root["url"], platform)
        candidates = ()
        if fixture:
            candidates = (root,)
        elif root_id is not None:
            if expected_id and root_id != expected_id:
                raise PlayerUnavailable("播放器打开的作品或分集与收藏不一致")
            expected_id = root_id
            candidates = (root, *_work_frames(frames, platform, root_id))
        elif not platform and root.get("mimeType", "").startswith("video/"):
            candidates = (root,)
        for frame in candidates:
            try:
                context = _frame_id(cdp,frame)
                source_cdns = ()
                source_referer = None
                xhs_work_id = None
                if platform == "douyin" and urlsplit(frame["url"]).hostname == "open.douyin.com":
                    source_cdns, source_referer = _DOUYIN_PLAYER_CDNS, "https://open.douyin.com/"
                elif platform == "xhs" and xhs_session.is_official_page(frame["url"]):
                    source_cdns, source_referer = public_social.XHS_CDN, "https://www.xiaohongshu.com/"
                    xhs_work_id = root_id[0]
                inspect = not inspected and bool(source_cdns)
                setup = ("globalThis.__pvlXhsWorkId=" + json.dumps(xhs_work_id)
                         + ";globalThis.__pvlInspectSource=" + ("true;" if inspect else "false;"))
                value = cdp.evaluate(setup + script, context)
            except RuntimeError:
                time.sleep(0.2)
                continue
            if value and value.get("error"):
                raise RuntimeError(value["error"])
            if value and "source" in value:
                inspected = True
                source = urlsplit(value["source"])
                if source.scheme == "https" and any(source.hostname == d or (source.hostname or "").endswith("." + d)
                                                     for d in source_cdns):
                    for attempt in range(2):
                        try:
                            return public_video.save_mp4(value["source"], source_cdns, directory/"player-original.mp4",
                                                         cdp.cancelled, referer=source_referer, duration=value["duration"])
                        except ValueError:
                            break
                        except (OSError, http.client.IncompleteRead) as exc:
                            _cancel(cdp.cancelled)
                            if value.get("published"):
                                # A transient CDN failure should use the normal queue backoff.
                                if not isinstance(exc, HTTPError) or exc.code in (408, 429) or exc.code >= 500:
                                    raise
                            if isinstance(exc, HTTPError) and 400 <= exc.code < 500:
                                break
                            if not attempt:
                                time.sleep(0.4)
                continue
            if value and value.get("ready"):
                return _write_recording(cdp,context,value["duration"],directory,progress=progress)
            if value and value.get("multiple"):
                problem = "页面有多个播放器，无法确定原作品"
            elif value and value.get("waitingReason"):
                problem = value["waitingReason"]
        time.sleep(0.4)
    raise PlayerUnavailable(problem)


def _with_duration(block, seconds):
    # Chrome streams a WebM with a finite-size Segment Info and no Duration. Add that metadata
    # in the header without buffering the video. Chrome's streaming output has no seek table.
    marker = b"\x15\x49\xa9\x66"
    index = block.find(marker, 0, 4096)
    if index < 0:
        raise RuntimeError("浏览器未生成预期的 WebM 文件头")
    start = index + len(marker)
    size_byte = block[start]
    width = 1
    while width <= 8 and not (size_byte & (0x80 >> (width-1))):
        width += 1
    if width > 8:
        raise RuntimeError("录制文件头无效")
    size = int.from_bytes(block[start:start+width], "big") & ((1 << (7*width)) - 1)
    finish = start + width + size
    if finish > len(block):
        raise RuntimeError("录制文件头不完整")
    if b"\x44\x89" in block[start+width:finish]:
        return block
    duration = b"\x44\x89\x88" + struct.pack(">d", seconds*1000)
    updated = size + len(duration)
    size_width = width if updated < (1 << (7*width)) - 1 else width + 1
    vint = (updated | (1 << (7*size_width))).to_bytes(size_width, "big")
    return block[:start] + vint + block[start+width:finish] + duration + block[finish:]


def _write_recording(cdp, context, duration, directory, *, progress=None):
    result = directory / "recording.webm"
    first = True
    end = time.monotonic() + duration + max(60, duration*0.15)
    with result.open("xb") as out:
        while time.monotonic() < end:
            _cancel(cdp.cancelled)
            value = cdp.evaluate("globalThis.__pvlRecording.read()",context)
            if value["error"]:
                raise RuntimeError(value["error"][:160])
            if value["encoded"]:
                block = base64.b64decode(value["encoded"], validate=True)
                out.write(_with_duration(block,duration) if first else block)
                if first and progress is not None:
                    progress(duration)
                first = False
            if value["done"]:
                if not value["complete"] or first:
                    raise RuntimeError("未生成完整的音视频文件")
                return result
            if not value["encoded"]:
                time.sleep(0.2)
    raise RuntimeError("录制超时，作品未完整播放")


def capture(url, workdir, cancelled, *, progress=None, xhs_root=None):
    directory = Path(workdir)
    directory.mkdir(parents=True,exist_ok=True)
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.port not in (None,443):
        raise RuntimeError("仅支持公开 HTTPS 作品或视频文件地址")
    platform = _platform(parts.hostname)
    if not platform and not parts.path.lower().endswith((".mp4",".webm")):
        raise RuntimeError("来源不是支持的作品页或 MP4、WebM 视频直链")
    outputs = (directory / "recording.webm", directory / "player-original.mp4")
    if any(path.exists() for path in outputs):
        raise RuntimeError("录制目录已存在同名文件")
    try:
        _cancel(cancelled)
        if platform == "xhs" and xhs_root is not None:
            with xhs_session.profile_lease(xhs_root) as profile:
                with _browser(directory, cancelled, xhs_session.DOMAINS, user_profile=profile, edge_only=True) as cdp:
                    return _record(cdp, url, directory, platform, progress=progress)
        if platform == "xhs":
            with _browser(directory, cancelled, xhs_session.DOMAINS, edge_only=True) as cdp:
                return _record(cdp, url, directory, platform, progress=progress)
        with _browser(directory,cancelled) as cdp:
            return _record(cdp,url,directory,platform,progress=progress)
    except BaseException as exc:
        for path in outputs:
            path.unlink(missing_ok=True)
        if isinstance(exc, (OSError, RuntimeError, KeyboardInterrupt, SystemExit)):
            raise
        raise RuntimeError("后台浏览器中断或当前来源不可用") from exc
