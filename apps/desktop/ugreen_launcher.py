"""Start the configured UGREEN client in the current Windows session when needed."""

import ctypes
import os
import subprocess
from ctypes import wintypes
from pathlib import Path
from threading import Lock


TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_NO_MORE_FILES = 18
PROCESS_GONE = (87, 1168)
INVALID_HANDLE = ctypes.c_void_p(-1).value


class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def kernel_functions():
    if os.name != "nt":
        raise OSError("绿联客户端自动启动需要 Windows。")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    entry = ctypes.POINTER(ProcessEntry)
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    bool_pointer = ctypes.POINTER(wintypes.BOOL)
    signatures = {
        "CreateToolhelp32Snapshot": (wintypes.HANDLE, [wintypes.DWORD, wintypes.DWORD]),
        "Process32FirstW": (wintypes.BOOL, [wintypes.HANDLE, entry]),
        "Process32NextW": (wintypes.BOOL, [wintypes.HANDLE, entry]),
        "ProcessIdToSessionId": (wintypes.BOOL, [wintypes.DWORD, dword_pointer]),
        "OpenProcess": (wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]),
        "QueryFullProcessImageNameW": (
            wintypes.BOOL, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, dword_pointer]
        ),
        "CloseHandle": (wintypes.BOOL, [wintypes.HANDLE]),
        "GetCurrentProcess": (wintypes.HANDLE, []),
        "IsProcessInJob": (wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE, bool_pointer]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(kernel, name)
        function.restype = result
        function.argtypes = arguments
    return kernel


def matching_pids(kernel, name):
    handle = kernel.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    processes = []
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        has_entry = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while has_entry:
            if entry.szExeFile.casefold() == name:
                processes.append(entry.th32ProcessID)
            has_entry = kernel.Process32NextW(handle, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != ERROR_NO_MORE_FILES:
            raise ctypes.WinError(error)
    finally:
        kernel.CloseHandle(handle)
    return processes


def session_id(kernel, pid):
    session = wintypes.DWORD()
    if not kernel.ProcessIdToSessionId(pid, ctypes.byref(session)):
        error = ctypes.get_last_error()
        if error in PROCESS_GONE:
            return None
        raise ctypes.WinError(error)
    return session.value


def process_image(kernel, pid):
    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error in PROCESS_GONE:
            return None
        raise ctypes.WinError(error)
    try:
        size = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            error = ctypes.get_last_error()
            if error in PROCESS_GONE:
                return None
            raise ctypes.WinError(error)
        return Path(path.value)
    finally:
        kernel.CloseHandle(handle)


def running_in_session(executable):
    kernel = kernel_functions()
    current = session_id(kernel, os.getpid())
    if current is None:
        raise OSError("无法确认片单当前的 Windows 登录会话。")
    for pid in matching_pids(kernel, executable.name.casefold()):
        if session_id(kernel, pid) == current and process_image(kernel, pid) == executable:
            return True
    return False


def in_job():
    kernel = kernel_functions()
    result = wintypes.BOOL()
    if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), None, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(result.value)


def launch_hidden(executable):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    flags = subprocess.CREATE_NO_WINDOW
    if in_job():
        flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    env = os.environ.copy()
    for key in ("TEMP", "TMP", "TMPDIR"):
        env.pop(key, None)
    profile = env.get("LOCALAPPDATA")
    if profile and (Path(profile) / "Temp").is_dir():
        # The independently running client must outlive the desktop service's temporary directory.
        env["TEMP"] = env["TMP"] = str(Path(profile) / "Temp")
    return subprocess.Popen(
        [str(executable)], cwd=str(executable.parent), env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        startupinfo=startup, creationflags=flags,
    )


class UgreenLauncher:
    def __init__(self, executable):
        self.executable = Path(executable)
        self.lock = Lock()
        self.process = None

    def ensure_running(self):
        """Return 'running' or 'started'; raise OSError so the caller can retry later."""
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                return "running"
            if not self.executable.is_absolute() or self.executable.suffix.lower() != ".exe":
                raise OSError("绿联客户端需配置为 Windows 上的可执行文件。")
            try:
                executable = self.executable.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise OSError("找不到已配置的绿联客户端。") from exc
            if not executable.is_file():
                raise OSError("找不到已配置的绿联客户端。")
            try:
                if running_in_session(executable):
                    return "running"
            except OSError as exc:
                raise OSError("无法检查当前 Windows 会话中的绿联客户端。") from exc
            try:
                process = launch_hidden(executable)
            except OSError as exc:
                raise OSError("无法在后台启动绿联客户端。") from exc
            try:
                exit_code = process.wait(timeout=0.35)
            except subprocess.TimeoutExpired:
                self.process = process
                return "started"
            if running_in_session(executable):
                return "running"
            raise OSError("绿联客户端启动后立即退出（退出码 {}）。".format(exit_code))


def configured_ugreen():
    if os.name != "nt":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\PersonalVideoLibrary") as key:
            value, kind = winreg.QueryValueEx(key, "UgreenClientPath")
    except FileNotFoundError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not value:
        return None
    if kind == winreg.REG_EXPAND_SZ:
        value = winreg.ExpandEnvironmentStrings(value)
    return UgreenLauncher(Path(value))
