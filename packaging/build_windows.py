"""Build the x64 Windows distribution using the installed .NET Framework compiler."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "apps/shell"
DEST = ROOT / "发布/片单"
PYTHON_URL = "https://www.python.org/ftp/python/3.14.10/python-3.14.10-embed-amd64.zip"
PYTHON_SHA = "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159"
SDK_URL = ("https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/1.0.3650.58/"
           "microsoft.web.webview2.1.0.3650.58.nupkg")
SDK_SHA = "911a472128c82ac8baa0c486c23342cc9dd6e7dc50d754e676726642ca065c60"
FEISHU_LOCK = ROOT / "packaging/feishu-win-x64.lock.json"
PROJECT_ASSETS = (
    "start.py", "backup.py", "apps/inbox/*.py", "apps/desktop/*.py", "apps/desktop/*.js",
    "apps/desktop/static/*.html", "apps/desktop/static/*.css", "apps/desktop/static/*.js",
    "apps/desktop/static/library-cover.jpg", "apps/desktop/third_party/reportlab_qr/qrencoder.py",
    "apps/desktop/third_party/reportlab_qr/NOTICE.md", "apps/desktop/third_party/reportlab_qr/ReportLab-LICENSE.txt",
    "apps/mobile/*.html", "apps/mobile/*.js", "apps/mobile/*.css", "apps/mobile/icon-*.png",
    "apps/mobile/manifest.webmanifest", "apps/mobile/platforms.svg",
    "apps/recorder/*.html", "apps/recorder/*.js", "apps/recorder/sample.webm",
    "apps/recorder/extension/*.html", "apps/recorder/extension/*.js", "apps/recorder/extension/manifest.json",
    "apps/recorder/extension/README.md", "db/inbox/schema.sql", "db/library/schema.sql",
)


def digest(file):
    value = hashlib.sha256()
    with file.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def download(url, expected, name, build_dir, cache):
    package = (cache / name) if cache and (cache / name).is_file() else build_dir / name
    if not package.exists():
        with urllib.request.urlopen(url, timeout=90) as source, package.open("xb") as out:
            shutil.copyfileobj(source, out)
    if digest(package) != expected:
        raise ValueError("SHA-256 mismatch: " + package.name)
    return package


def install_feishu(runtime, work, cache):
    # Keep the SDK wheel compressed. Extracting its 10,000+ Python modules costs
    # tens of thousands of filesystem operations on each distribution copy.
    folder_name = "feishu-sdk-" + digest(FEISHU_LOCK)[:16]
    target = runtime.parent / folder_name
    sdk_archive = "lark-sdk.whl"
    # Rename on the same volume so another build or worker can never observe
    # a partially populated dependency directory or partially written ._pth.
    staging_base = work if work.drive.lower() == runtime.drive.lower() else runtime.parent
    if not target.is_dir():
        with tempfile.TemporaryDirectory(dir=str(staging_base)) as staging:
            staged = Path(staging) / folder_name
            staged.mkdir()
            for wheel in json.loads(FEISHU_LOCK.read_text(encoding="utf-8")):
                url = wheel["url"]
                name = url.rsplit("/", 1)[-1]
                file = download(url, wheel["sha256"], name, work, cache)
                if name.startswith("lark_oapi-"):
                    shutil.copyfile(file, staged / sdk_archive)
                else:
                    with zipfile.ZipFile(file) as package:
                        package.extractall(staged)
            try:
                staged.rename(target)
            except FileExistsError:
                if not target.is_dir():
                    raise

    # Probe the exact bundled interpreter offline before switching its search path.
    subprocess.run([str(runtime / "python.exe"), "-B", "-c",
                    "import sys; sys.path[:0] = sys.argv[1:]; import lark_oapi as lark; "
                    "from Crypto.Cipher import AES; "
                    "assert callable(lark.ws.Client); "
                    "lark.EventDispatcherHandler.builder('', '').register_p2_im_message_receive_v1(lambda e: None).build()",
                    str(target), str(target / sdk_archive)], cwd=str(work), check=True)
    config = next(runtime.glob("python*._pth"))
    lines = [line for line in config.read_text(encoding="utf-8").splitlines()
             if not line.startswith("../feishu-sdk-")]
    lines.extend(("../" + folder_name, "../" + folder_name + "/" + sdk_archive))
    new_config = "\n".join(lines) + "\n"
    if config.read_text(encoding="utf-8") != new_config:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(staging_base),
                                         prefix=config.name + "-", delete=False) as update:
            update.write(new_config)
        change = Path(update.name)
        try:
            os.replace(change, config)
        finally:
            change.unlink(missing_ok=True)


def assets(destination):
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "packaging/新机首次配置.cmd", destination.parent.parent / "新机首次配置.cmd")
    for pattern in PROJECT_ASSETS:
        files = list(ROOT.glob(pattern))
        if not files:
            raise FileNotFoundError("缺少发行所需资源：" + pattern)
        for source in files:
            target = destination / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def build(work, dest, cache):
    output = work / "output"
    app = output / "app"
    runtime = app / "runtime"
    runtime.mkdir(parents=True)
    with zipfile.ZipFile(download(PYTHON_URL, PYTHON_SHA, "python.zip", work, cache)) as runtime_zip:
        runtime_zip.extractall(runtime)
    config = next(runtime.glob("python*._pth"))
    config.write_text(config.read_text(encoding="utf-8") + "\n../project\n", encoding="utf-8")
    install_feishu(runtime, work, cache)
    with zipfile.ZipFile(download(SDK_URL, SDK_SHA, "webview.zip", work, cache)) as sdk:
        files = {
            "lib/net462/Microsoft.Web.WebView2.WinForms.dll": app / "Microsoft.Web.WebView2.WinForms.dll",
            "lib/net462/Microsoft.Web.WebView2.Core.dll": app / "Microsoft.Web.WebView2.Core.dll",
            "runtimes/win-x64/native/WebView2Loader.dll": app / "WebView2Loader.dll",
            "LICENSE.txt": app / "WebView2-LICENSE.txt",
            "NOTICE.txt": app / "WebView2-NOTICE.txt",
        }
        for member, target in files.items():
            with sdk.open(member) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    assets(app / "project")
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    exe = output / "片单.exe"
    subprocess.run([str(compiler), "/nologo", "/target:winexe", "/optimize+", "/platform:x64", "/utf8output",
                    "/codepage:65001", "/out:" + str(exe), "/win32manifest:" + str(SHELL / "application.manifest"),
                    "/win32icon:" + str(SHELL / "片单.ico"), "/reference:System.Windows.Forms.dll",
                    "/reference:System.Drawing.dll", "/reference:System.Web.Extensions.dll",
                    "/reference:" + str(app / "Microsoft.Web.WebView2.WinForms.dll"),
                    "/reference:" + str(app / "Microsoft.Web.WebView2.Core.dll")]
                   + [str(f) for f in sorted(SHELL.glob("*.cs"))], check=True)
    shutil.copy2(SHELL / "application.config", output / "片单.exe.config")
    subprocess.run([str(runtime / "python.exe"), "-B", "-c",
                    "from apps.desktop import service; from apps.inbox import service; import sqlite3, ssl"],
                   cwd=str(app / "project"),check=True)
    if dest.exists():
        raise ValueError("发行目录已经存在；请指定新的 --output 或使用 --assets-only 刷新界面资源。")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(output, dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEST)
    parser.add_argument("--cache", type=Path, help="directory of verified python.zip, webview.zip and/or wheels")
    parser.add_argument("--assets-only", action="store_true")
    parser.add_argument("--refresh-feishu", action="store_true", help="install checked SDK wheels in an existing build")
    args = parser.parse_args()
    if args.assets_only or args.refresh_feishu:
        if not (args.output / "片单.exe").is_file():
            raise ValueError("请先完成 Windows 构建。")
        if args.assets_only:
            assets(args.output / "app/project")
    if args.refresh_feishu or not args.assets_only:
        with tempfile.TemporaryDirectory(prefix="piandan-build-") as folder:
            os.environ.update(TEMP=folder, TMP=folder, TMPDIR=folder)
            if args.refresh_feishu:
                install_feishu(args.output.resolve() / "app/runtime", Path(folder), args.cache)
            else:
                build(Path(folder), args.output, args.cache)
    print(args.output / "片单.exe")


if __name__ == "__main__":
    main()
