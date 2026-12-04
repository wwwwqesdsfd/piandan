"""One local Microsoft Edge profile for the user's Xiaohongshu web session."""

import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from start import single_instance


LOGIN_URL = "https://www.xiaohongshu.com/login"
DOMAINS = ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "xhs.cn", "xhscdn.com")
PROFILE_FOLDER = ".xhs-edge"
EDGE_MISSING = "未找到 Microsoft Edge。请安装桌面版 Edge，再回到片单登录或重试。"
LOGIN_MESSAGE = "小红书要求登录。请在电脑片单打开「小红书登录」，在片单专用的 Edge 窗口完成登录。"
RESTRICTED_MESSAGE = "小红书提示当前网络存在风险，限制了网页访问。请在网络恢复后重新打开小红书登录。"


class XhsLoginRequired(RuntimeError):
    def __init__(self):
        super().__init__(LOGIN_MESSAGE)


class XhsProfileBusy(RuntimeError):
    def __init__(self):
        super().__init__("片单专用的 Edge 正在处理小红书任务，稍后自动继续。")


class XhsAccessRestricted(RuntimeError):
    def __init__(self):
        super().__init__(RESTRICTED_MESSAGE)


def is_official_page(url):
    page = urlsplit(url)
    return (page.scheme == "https" and page.hostname in ("www.xiaohongshu.com", "xiaohongshu.com")
            and page.username is None and page.port in (None, 443))


# Read only rendered account UI on an official top-level page. A sign-in button in the
# sidebar also appears on publicly playable notes and is not evidence of a login gate.
_VISIBLE = """
    const visible = el => {
        const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0 &&
            r.top < innerHeight && r.left < innerWidth &&
            s.display !== "none" && s.visibility !== "hidden" && s.opacity !== "0";
    };
"""
LOGIN_PROMPT = """(() => {""" + _VISIBLE + """
    return Array.from(document.querySelectorAll(
        '[role="dialog"], [aria-modal="true"], .login-container, .login-modal, .login-panel'
    )).some(el => visible(el) && /扫码登录|验证码登录|手机号登录|手机登录|登录后查看|登录后观看|登录后继续|打开小红书.{0,12}扫码/.test(el.innerText || ""));
})()"""
_RESTRICTED = r"""(() => {
    const text = document.body?.innerText || "";
    return (/^\/website-login\/error\/?$/.test(location.pathname) || document.title.includes("安全限制")) &&
        /当前网络存在风险|切换可靠网络后重试/.test(text);
})()"""
PAGE_GATE = "(" + _RESTRICTED + " ? 'network-risk' : " + LOGIN_PROMPT + " ? 'login' : '')"
_SIGNED_IN = r"""(() => {""" + _VISIBLE + r"""
    return Array.from(document.querySelectorAll('a[href*="/user/profile/"]')).some(a => {
        if (!visible(a) || !/^\/(?:user\/profile)\/[a-f\d]{16,32}\/?$/i.test(a.pathname) ||
            a.origin !== location.origin) return false;
        const label = (a.getAttribute("aria-label") || a.innerText || "").trim();
        return /^(我|我的|个人主页|我的主页|Me|Profile)$/i.test(label) &&
            !!a.closest('nav, aside, [role="navigation"], .side-bar, .sidebar, .channel-list, .channel-my, .bottom-menu');
    }) || Array.from(document.querySelectorAll('button, [role="button"], a, [role="menuitem"]'))
        .some(el => visible(el) && /^(退出登录|退出当前账号|Log out)$/i.test((el.innerText || "").trim()));
})()"""


@contextmanager
def profile_lease(root, wait=None):
    folder = Path(root) / PROFILE_FOLDER
    folder.mkdir(mode=0o700, exist_ok=True)
    while True:
        with single_instance(folder / "active.lock") as acquired:
            if acquired:
                profile = folder / "profile"
                profile.mkdir(mode=0o700, exist_ok=True)
                yield profile
                return
        if wait is None:
            raise XhsProfileBusy()
        if wait.wait(0.3):
            raise RuntimeError("小红书登录已关闭")


class XhsSession:
    def __init__(self, root, on_ready):
        self.root = Path(root)
        self.marker = self.root / PROFILE_FOLDER / "ready"
        self.on_ready = on_ready
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.state = "ready" if self.ready_id() else "idle"
        self.message = ("片单专用的 Edge 已记住小红书登录，可在后台保存视频。" if self.state == "ready"
                        else "在片单专用的 Edge 窗口登录小红书后，片单可以在后台保存视频。")

    def ready_id(self):
        """Local confirmation generation, independent of any platform credential."""
        try:
            value = self.marker.read_text(encoding="ascii")
        except (OSError, UnicodeError):
            return None
        return value if re.fullmatch("[0-9a-f]{32}", value) else None

    def status(self):
        with self.lock:
            return {"state": self.state, "message": self.message}

    def require_login(self, expected_id=None):
        with self.lock:
            if expected_id is not None and (self.ready_id() or "") != expected_id:
                return
            self.marker.unlink(missing_ok=True)
            if self.state not in ("opening", "waiting"):
                self.state, self.message = "idle", LOGIN_MESSAGE

    def open_login(self):
        with self.lock:
            if not self.stop.is_set() and not (self.thread and self.thread.is_alive()):
                self.state, self.message = "opening", "正在等待并打开片单专用的 Edge 登录窗口。"
                self.thread = threading.Thread(target=self._login, name="xhs-login", daemon=True)
                self.thread.start()
            return self.status()

    def _confirm_in_browser(self, cdp):
        from . import browser_capture

        result = cdp.call("Page.navigate", {"url": LOGIN_URL}, timeout=35)
        if result.get("errorText") not in (None, "", "net::ERR_ABORTED"):
            raise RuntimeError("小红书登录页面打不开，请检查电脑网络后再试。")
        with self.lock:
            self.state, self.message = "waiting", "请在打开的 Edge 窗口登录小红书。看到自己的「我」入口后，片单会自动继续。"
        deadline = time.monotonic() + 600
        while not self.stop.is_set() and time.monotonic() < deadline:
            frame = cdp.call("Page.getFrameTree")["frameTree"]["frame"]
            if is_official_page(frame["url"]):
                try:
                    context = browser_capture._frame_id(cdp, frame)
                    restricted = cdp.evaluate(_RESTRICTED, context)
                    login_route = browser_capture._requires_login(frame["url"], "xhs")
                    if not restricted and not login_route and cdp.evaluate(_SIGNED_IN, context):
                        return
                except RuntimeError:
                    pass  # A successful sign-in navigates and replaces the login frame.
                else:
                    if restricted:
                        raise XhsAccessRestricted()
            self.stop.wait(0.5)
        raise RuntimeError("本次未确认小红书登录，可重新打开登录窗口。")

    def _login(self):
        from . import browser_capture

        try:
            with profile_lease(self.root, wait=self.stop) as profile:
                with browser_capture._browser(tempfile.gettempdir(), self.stop.is_set, DOMAINS,
                                              user_profile=profile, interactive=True, edge_only=True) as cdp:
                    self._confirm_in_browser(cdp)
                with self.lock:
                    if self.stop.is_set():
                        return
                    # Publish only after the browser has flushed its own storage.
                    pending = self.marker.with_suffix(".tmp")
                    pending.write_text(uuid.uuid4().hex, encoding="ascii")
                    pending.replace(self.marker)
                    self.state, self.message = "ready", "Edge 已记住小红书登录，片单会在后台继续保存等待中的视频。"
        except Exception as exc:
            if not self.stop.is_set():
                with self.lock:
                    self.state = "error"
                    if isinstance(exc, RuntimeError) and str(exc) in (
                        "小红书登录页面打不开，请检查电脑网络后再试。", "本次未确认小红书登录，可重新打开登录窗口。",
                        EDGE_MISSING, "无法启动独立后台浏览器",
                        "当前运行环境缺少片单自带的浏览器连接组件", RESTRICTED_MESSAGE,
                        "片单专用 Edge 未能正常关闭，请重新连接小红书账号。",
                    ):
                        self.message = str(exc)
                    else:
                        self.message = "未能确认小红书登录。请重新打开窗口，登录后等待片单自动关闭它。"
            return
        self.on_ready()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=7)
