"""Prepare a fresh Windows library for a UGREEN directory share, without starting services."""

import json
import os
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import stat
import sys

from apps.desktop import library, nas_autopublish, nas_storage, nas_sync
from apps.inbox import public_mobile
from start import single_instance


REG_KEY = r"Software\PersonalVideoLibrary"
IN_PROGRESS = ".piandan-first-setup"


def validate_client(value):
    path = Path(value)
    if (not path.is_absolute() or not path.is_file()
            or path.stem.lower().replace("_", "").replace(" ", "") != "ugreennas"
            or path.suffix.lower() != ".exe"):
        raise ValueError("请选择已安装的绿联私有云客户端 UGREEN_Nas.exe。右击它的快捷方式，在属性中复制「目标」。")
    with path.open("rb") as exe:
        if exe.read(2) != b"MZ":
            raise ValueError("所选文件不是 Windows 可执行程序。")
    return path


def check_work_directory(path, directories, files):
    nas_sync.plain_directory(path)
    for child in path.iterdir():
        info = child.lstat()
        if not nas_sync.is_link(info):
            if child.name in directories and stat.S_ISDIR(info.st_mode):
                continue
            if child.name in files and stat.S_ISREG(info.st_mode):
                continue
        raise ValueError("配置目录中已有其他文件，请检查并使用新的空目录。")


def require_unused(data):
    marker = data / IN_PROGRESS
    if not data.exists():
        return
    nas_sync.plain_directory(data)
    entries = {p.name for p in data.iterdir()}
    if marker.is_dir():
        check_work_directory(data, {IN_PROGRESS, "library", library.NAS_FOLDER}, {"launcher.lock", "public-mobile.json"})
        check_work_directory(marker, set(), {"public-mobile.json"})
        root = data / "library"
        sync = data / library.NAS_FOLDER
        if sync.exists():
            check_work_directory(sync, {library.NAS_MOBILE_FOLDER}, set())
        if root.exists():
            check_work_directory(root, {"media", "pending"}, {"library.sqlite", "library.sqlite-journal",
                                                               "library.sqlite-shm", "library.sqlite-wal"})
        for folder in (root / "media", root / "pending", sync / library.NAS_MOBILE_FOLDER):
            if folder.exists():
                check_work_directory(folder, set(), set())
        db_path = root / "library.sqlite"
        if db_path.exists():
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='items'").fetchone():
                    if db.execute("SELECT 1 FROM items LIMIT 1").fetchone():
                        raise ValueError("此片单已开始使用，请双击「片单.exe」打开。")
        return
    if entries:
        raise ValueError("该目录已有文件或原片单。新机配置需要空目录；已有片单请双击「片单.exe」。")


def prepare(data, executable, origin, save_settings):
    if (not data.is_absolute() or data == Path(data.anchor) or ".." in data.parts
            or data.drive.startswith("\\\\")):
        raise ValueError(r"请选择磁盘内的完整数据目录，例如 D:\片单。")
    client = validate_client(executable)
    if origin:
        origin = public_mobile.validate_origin(origin)
        if not origin.endswith(".ts.net"):
            raise ValueError("请填写 Tailscale Funnel 显示的 HTTPS 根网址，域名以 .ts.net 结尾。")
    require_unused(data)
    data.mkdir(parents=True, exist_ok=True)
    nas_sync.plain_directory(data)
    marker = data / IN_PROGRESS
    marker.mkdir(exist_ok=True)
    with single_instance(data / "launcher.lock") as acquired:
        if not acquired:
            raise ValueError("此目录的片单或首次配置正在运行，请关闭后再试。")
        require_unused(data)
        root = data / "library"
        destination = data / library.NAS_FOLDER
        (destination / library.NAS_MOBILE_FOLDER).mkdir(parents=True, exist_ok=True)
        library.initialize(root)
        sync = nas_sync.NasSync(root)
        sync.configure(str(destination))
        with library.connection(root) as db:
            nas_storage.enable(db, root)
        nas_autopublish.prepare(root)
        saved = public_mobile.configured_origin(data)
        if origin and saved and saved != origin:
            raise ValueError("此目录已有不同的公网地址。请使用首次填写的地址或留空继续。")
        staging = marker / "public-mobile.json"
        if staging.exists() and not origin:
            origin = public_mobile.configured_origin(marker)
        if origin and not saved:
            staging.write_text(json.dumps({"origin": origin}) + "\n", encoding="utf-8")
            # On Windows a concurrent writer's existing destination is never replaced.
            staging.rename(data / "public-mobile.json")
        save_settings(data, client)
        marker.rmdir()


def registry_value(name):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            value, kind = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    if kind == winreg.REG_EXPAND_SZ:
        value = winreg.ExpandEnvironmentStrings(value)
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("当前 Windows 用户已有无效的片单路径，请先检查原片单设置。")
    return Path(value)


def ensure_fresh_profile(data):
    configured = registry_value("DataDirectory")
    if configured is not None and configured != data:
        raise ValueError("当前 Windows 用户已指定其他片单数据目录，请打开原片单。")
    previous = configured or Path(os.environ["LOCALAPPDATA"]) / "PersonalVideoLibrary"
    if previous.exists():
        require_unused(previous)


@contextmanager
def setup_lock():
    # The registry selects one library for the Windows account, even when two
    # setup windows chose different target directories. This lock owns no files.
    import ctypes
    from ctypes import wintypes
    import uuid
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    user = uuid.uuid5(uuid.NAMESPACE_OID, os.environ["LOCALAPPDATA"].casefold())
    handle = kernel.CreateMutexW(None, False, "Global\\PiandanFirstSetup-" + user.hex)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if ctypes.get_last_error() == 183:
            raise ValueError("此 Windows 用户已有一个首次配置窗口正在处理，请稍后重试。")
        yield
    finally:
        kernel.CloseHandle(handle)


def register(data, client):
    import winreg
    ensure_fresh_profile(data)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
        if (existing := registry_value("UgreenClientPath")) and existing != client:
            raise ValueError("当前 Windows 用户已关联其他绿联客户端，请选择原来的可执行文件。")
        winreg.SetValueEx(key, "UgreenClientPath", 0, winreg.REG_SZ, str(client))
        winreg.SetValueEx(key, "DataDirectory", 0, winreg.REG_SZ, str(data))


def main():
    print("片单 · 新机首次配置\n请先安装绿联私有云，保留完整的片单发行目录。")
    print("已有片单请直接打开「片单.exe」。以下步骤用于新建收藏库。\n")
    try:
        raw = input(r"新数据目录 [D:\片单]：").strip().strip('"')
        data = Path(raw or r"D:\片单")
        ensure_fresh_profile(data)
        require_unused(data)
        suggested = registry_value("UgreenClientPath")
        hint = f" [{suggested}]" if suggested else ""
        raw = input("绿联私有云 UGREEN_Nas.exe 完整路径" + hint + "：").strip().strip('"')
        executable = validate_client(raw or suggested or "")
        origin = input("自己的 Tailscale Funnel HTTPS 根网址（只用局域网可留空）：").strip()
        with setup_lock():
            ensure_fresh_profile(data)
            prepare(data, executable, origin, register)
        print(f"\n完成。请在绿联中将「{data / library.NAS_FOLDER}」与 NAS 的「播单视频」建立同步任务。")
        print("接下来打开「片单.exe」，在收藏页的「后台保存与同步」中填写「手机播放」文件夹分享。")
    except (OSError, ValueError, sqlite3.Error, EOFError) as exc:
        print(f"\n配置未完成。{exc}")
        return 1
    except KeyboardInterrupt:
        print("\n已取消。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
