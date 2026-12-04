# Windows 窗口版

从项目的发布目录打开 `片单.exe`。同目录的 `app` 包含程序资源和随附 Python 运行时，移动程序时可复制整个“片单”目录。窗口使用 Windows 的 Microsoft Edge WebView2 Evergreen 运行时。

默认收藏与手机配对数据在 `%LOCALAPPDATA%\PersonalVideoLibrary`，沿用已有收藏库。独立的窗口配置存放在该目录的 `window-profile`。双击已运行的应用会唤起同一主窗口。关闭主窗口会收至系统托盘；托盘菜单可再次打开窗口、打开配对页，或退出并停止本应用启动的服务。已单独运行的局域网服务在窗口版退出后仍可使用。

## 构建

在 Windows x64 上从项目根目录运行 `python -B packaging/build_windows.py`。构建工具使用 Windows .NET Framework 编译器，从官方源获取固定版本的 Python 3.14 嵌入式发行包、Microsoft WebView2 SDK 和飞书 Python SDK。飞书依赖锁定在 `feishu-win-x64.lock.json`，构建会校验所有下载的 SHA-256。应用从本机加载依赖，启用飞书收件后才需要连接飞书。

默认发行目录为 `发布/片单`。发布新版时从干净源码构建，使用 `--output <新目录>` 生成独立程序目录，再压缩整个目录。构建器按资源清单复制程序文件，运行时使用 Windows 临时目录。测试现有版本的网页和 Python 代码时，可在服务关闭后运行 `python -B packaging/build_windows.py --assets-only`。窗口应用支持 `--data-dir`、`--desktop-port`、`--inbox-port` 供独立测试使用，`--exit` 可请求退出对应数据目录的运行实例。

随包的 Python 许可证位于 `app/runtime/LICENSE.txt`。WebView2 SDK 的许可证和声明位于 `app/WebView2-LICENSE.txt` 和 `app/WebView2-NOTICE.txt`。飞书和其他 Python 依赖保留 wheel 包内的许可证，二维码组件的声明位于 `app/project/apps/desktop/third_party/reportlab_qr`。

将旧发行版升级为支持飞书的版本时，退出片单，然后运行 `python -B packaging/build_windows.py --assets-only --refresh-feishu`。有离线构建缓存时可传入 `--cache <目录>`，按锁文件保留 wheel 原始文件名即可。直接运行项目源码时，可在运行片单的 Python 环境先安装 `lark-oapi==1.9.0`。
