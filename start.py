"""Start and stop the single-user video library on this computer."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import webbrowser

from apps.inbox import public_mobile

ROOT = Path(__file__).resolve().parent


def default_data_dir():
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\PersonalVideoLibrary") as key:
                value, _ = winreg.QueryValueEx(key, "DataDirectory")
        except FileNotFoundError:
            pass
        else:
            if not isinstance(value, str) or not Path(value.strip()).is_absolute():
                raise ValueError("片单数据目录需要填写完整路径。")
            return Path(value.strip())
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "PersonalVideoLibrary" if base else Path.home() / "PersonalVideoLibrary"


@contextlib.contextmanager
def single_instance(path):
    with path.open("a+b") as handle:
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            yield False
            return
        yield True


def read_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def start_child(module, args, log, env):
    return subprocess.Popen([sys.executable, "-B", "-m", module] + list(map(str, args)),
                            cwd=str(ROOT), stdout=log, stderr=log, env=env)


def check_port(host, port):
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1 到 65535 之间。")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise RuntimeError("端口 {} 已占用或不可用，请选择其他端口。".format(port)) from exc


def wait_ready(child, url):
    deadline = time.monotonic() + 15
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError("服务启动失败，请检查日志和端口。")
        try:
            with opener.open(url + "/health", timeout=.8) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(.15)
    raise RuntimeError("服务启动超时，请检查日志。")


def run(settings):
    data = (settings.data_dir or default_data_dir()).expanduser().resolve()
    data.mkdir(parents=True, exist_ok=True)
    state_path, stop_path = data / "launcher.json", data / "stop.request"
    with single_instance(data / "launcher.lock") as acquired:
        if settings.command == "stop":
            if acquired:
                print("收藏库已停止。")
            else:
                state = read_state(state_path)
                if not state.get("session"):
                    raise RuntimeError("服务仍在启动，请稍后再次停止。")
                stop_path.write_text(state["session"], encoding="ascii")
                deadline = time.monotonic() + 15
                while read_state(state_path).get("session") == state["session"]:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("已请求停止，服务仍在退出，请稍后检查。")
                    time.sleep(.15)
                print("收藏库已停止。")
            return
        if not acquired:
            state = read_state(state_path)
            if state.get("url") and not settings.no_browser:
                webbrowser.open(state["url"] + ("/static/pair.html" if settings.pair else ""))
            print("此数据目录已运行。", state.get("url",""), flush=True)
            if settings.lan and not state.get("lan"):
                print("要启用局域网，请先运行“停止收藏库.cmd”，再运行“启动局域网.cmd”。", flush=True)
            return
        if settings.inbox_url and (not settings.sync_token_file or settings.lan):
            raise ValueError("独立收件箱需要 --sync-token-file；--lan 仅用于本机收件箱。")
        check_port("127.0.0.1", settings.desktop_port)
        if not settings.inbox_url:
            if settings.inbox_port == settings.desktop_port:
                raise ValueError("收件箱和电脑端需要使用不同的端口。")
            check_port("0.0.0.0" if settings.lan else "127.0.0.1", settings.inbox_port)
        session = str(uuid.uuid4())
        children = []
        local_url = "http://127.0.0.1:" + str(settings.desktop_port)
        inbox_url = settings.inbox_url or "http://127.0.0.1:" + str(settings.inbox_port)
        inbox_dir = data / "inbox"
        mobile_origin = public_mobile.configured_origin(data) if not settings.inbox_url else None
        mobile_args = ["--public-mobile-origin", mobile_origin] if mobile_origin else []
        with tempfile.TemporaryDirectory(prefix="personal-video-run-") as work, \
                (data / "service.log").open("ab") as log:
            env = dict(os.environ, TEMP=work, TMP=work, TMPDIR=work, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
            try:
                if not settings.inbox_url:
                    bind = "0.0.0.0" if settings.lan else "127.0.0.1"
                    inbox = start_child("apps.inbox.service", ["--data-dir",inbox_dir,"--host",bind,"--port",settings.inbox_port,
                                                              "--library-dir",data / "library"] + mobile_args,log,env)
                    children.append(inbox)
                    wait_ready(inbox,inbox_url)
                sync_token = settings.sync_token_file or inbox_dir / "sync.token"
                submit_token = settings.submit_token_file or (None if settings.inbox_url else inbox_dir / "submit.token")
                desktop_args = ["--data-dir",data / "library","--host","127.0.0.1","--port",settings.desktop_port,
                                "--inbox-url",inbox_url,"--sync-token-file",sync_token]
                if submit_token:
                    desktop_args += ["--submit-token-file",submit_token]
                if not settings.inbox_url:
                    desktop_args += ["--phone-token-file",inbox_dir / "phone.token"]
                if settings.lan:
                    desktop_args += ["--lan"]
                desktop = start_child("apps.desktop.service",desktop_args + mobile_args,log,env)
                children.append(desktop)
                wait_ready(desktop,local_url)
                draft_state = state_path.with_suffix(".new")
                draft_state.write_text(json.dumps({"session":session,"url":local_url,"lan":settings.lan}),encoding="utf-8")
                os.replace(str(draft_state),str(state_path))
                print("电脑收藏库",local_url, "\n数据目录",data,flush=True)
                if settings.lan:
                    print("手机配对页面", local_url + "/static/pair.html", flush=True)
                if not settings.no_browser:
                    webbrowser.open(local_url + ("/static/pair.html" if settings.pair else ""))
                while all(child.poll() is None for child in children):
                    if stop_path.exists() and stop_path.read_text(encoding="ascii").strip() == session:
                        break
                    time.sleep(.4)
                else:
                    raise RuntimeError("子服务已退出，请查看 " + str(data / "service.log"))
            finally:
                for child in reversed(children):
                    if child.poll() is None:
                        child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                if read_state(state_path).get("session") == session:
                    state_path.unlink()
                if stop_path.exists() and stop_path.read_text(encoding="ascii").strip() == session:
                    stop_path.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["start","stop"], nargs="?",default="start")
    parser.add_argument("--data-dir",type=Path)
    parser.add_argument("--inbox-port",type=int,default=8781)
    parser.add_argument("--desktop-port",type=int,default=8782)
    parser.add_argument("--inbox-url")
    parser.add_argument("--sync-token-file",type=Path)
    parser.add_argument("--submit-token-file",type=Path)
    parser.add_argument("--lan",action="store_true",help="allow phones on a trusted LAN to access the inbox")
    parser.add_argument("--pair",action="store_true",help="open the phone pairing page on this computer")
    parser.add_argument("--no-browser",action="store_true")
    try:
        run(parser.parse_args())
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc,file=sys.stderr)
        sys.exit(1)
