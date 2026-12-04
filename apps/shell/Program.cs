using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: System.Reflection.AssemblyTitle("片单")]
[assembly: System.Reflection.AssemblyProduct("片单 · 个人视频收藏库")]
[assembly: System.Reflection.AssemblyDescription("收集分散在不同平台上的视频，在电脑上集中观看")]
[assembly: System.Reflection.AssemblyVersion("1.0.0.0")]

namespace Piandan {
    internal static class Program {
        [STAThread]
        static void Main(string[] args) {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            try {
                Settings settings = new Settings(args);
                string id;
                using (var sha = SHA256.Create()) {
                    id = BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(settings.Data.ToUpperInvariant()))).Replace("-", "").Substring(0, 24);
                }
                string key = @"Local\Piandan-" + id;
                bool first;
                using (var mutex = new Mutex(true, key, out first))
                using (var open = new EventWaitHandle(false, EventResetMode.AutoReset, key + "-open"))
                using (var exit = new EventWaitHandle(false, EventResetMode.AutoReset, key + "-exit")) {
                    if (settings.Exit) { if (!first) exit.Set(); return; }
                    if (!first) { AllowSetForegroundWindow(-1); open.Set(); return; }
                    using (var temp = new RunTemp(settings.Data, id))
                    using (var context = new ShellContext(settings, open, exit, temp)) {
                        Application.Run(context);
                    }
                }
            } catch (Exception ex) {
                MessageBox.Show(ex.Message, "片单", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }
        [DllImport("user32.dll")] private static extern bool AllowSetForegroundWindow(int processId);
    }

    internal class Settings {
        public string Data;
        public int DesktopPort = 8782, InboxPort = 8781;
        public bool Exit;
        public readonly string Bundle = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "app");
        public string Desktop { get { return "http://127.0.0.1:" + DesktopPort; } }
        public string Inbox { get { return "http://127.0.0.1:" + InboxPort; } }
        public Settings(string[] args) {
            for (int i = 0; i < args.Length; i++) {
                switch (args[i]) {
                    case "--data-dir": Data = Path.GetFullPath(args[++i]); break;
                    case "--desktop-port": DesktopPort = ParsePort(args[++i]); break;
                    case "--inbox-port": InboxPort = ParsePort(args[++i]); break;
                    case "--exit": Exit = true; break;
                    default: throw new ArgumentException("无法识别启动参数 " + args[i]);
                }
            }
            Data = Path.GetFullPath(Data ?? DefaultDataDirectory());
            if (Data.Length > Path.GetPathRoot(Data).Length) Data = Data.TrimEnd(Path.DirectorySeparatorChar);
            if (DesktopPort == InboxPort) throw new ArgumentException("窗口与收件箱需要不同的端口。");
        }
        private static string DefaultDataDirectory() {
            using (var key = Registry.CurrentUser.OpenSubKey(@"Software\PersonalVideoLibrary")) {
                object value = key == null ? null : key.GetValue("DataDirectory", null, RegistryValueOptions.DoNotExpandEnvironmentNames);
                if (value != null) {
                    string path = value as string;
                    if (String.IsNullOrWhiteSpace(path)) throw new InvalidDataException("片单数据目录需要填写完整路径。");
                    path = path.Trim().Replace('/', '\\');
                    bool drivePath = path.Length >= 3 && Char.IsLetter(path[0]) && path[1] == ':' && path[2] == '\\';
                    if (!drivePath && !path.StartsWith(@"\\", StringComparison.Ordinal))
                        throw new InvalidDataException("片单数据目录需要填写完整路径。");
                    return path;
                }
            }
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "PersonalVideoLibrary");
        }
        private static int ParsePort(string text) {
            int p; if (int.TryParse(text, out p) && p > 0 && p < 65536) return p;
            throw new ArgumentException("端口无效。");
        }
    }

    internal class ShellContext : ApplicationContext {
        private readonly Settings options;
        private readonly ServiceHost services;
        private readonly NativeWindowForm home;
        private readonly Icon icon;
        private readonly RunTemp temp;
        private readonly NotifyIcon tray;
        private readonly System.Windows.Forms.Timer signals;
        private CoreWebView2Environment environment;
        private bool closing, loaded, balloonShown;
        private Task startup;

        public ShellContext(Settings settings, EventWaitHandle open, EventWaitHandle exit, RunTemp tempScope) {
            options = settings;
            temp = tempScope;
            services = new ServiceHost(options, temp);
            icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            home = new NativeWindowForm(icon);
            home.Shown += async delegate {
                startup = Initialize();
                try { await startup; }
                catch (Exception ex) {
                    if (closing) return;
                    MessageBox.Show(home, ex.Message, "片单启动失败", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    Quit();
                }
            };
            home.FormClosing += delegate(object sender, FormClosingEventArgs e) {
                if (closing) return;
                if (e.CloseReason != CloseReason.UserClosing) { e.Cancel = true; Quit(); return; }
                e.Cancel = true; home.Hide();
                if (!balloonShown) {
                    balloonShown = true;
                    tray.ShowBalloonTip(3000, "片单仍在运行", "点击托盘图标可返回收藏库。", ToolTipIcon.Info);
                }
            };
            var menu = new ContextMenuStrip();
            menu.Items.Add("打开片单", null, delegate { Restore(); });
            menu.Items.Add("手机配对", null, delegate { Restore(); if (loaded) home.View.Source = new Uri(options.Desktop + "/static/pair.html"); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("退出片单", null, delegate { Quit(); });
            tray = new NotifyIcon { Icon = icon, Text = "片单 · 个人视频收藏库", ContextMenuStrip = menu, Visible = true };
            tray.MouseClick += delegate(object sender, MouseEventArgs e) { if (e.Button == MouseButtons.Left) Restore(); };
            signals = new System.Windows.Forms.Timer { Interval = 220 };
            signals.Tick += delegate { if (exit.WaitOne(0)) Quit(); else if (open.WaitOne(0)) Restore(); };
            signals.Start();
            home.Show();
        }
        private async Task Initialize() {
            CoreWebView2Environment.SetLoaderDllFolderPath(options.Bundle);
            await Task.Run((Action)services.Start);
            if (closing) return;
            try {
                environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(options.Data, "window-profile"));
            } catch (WebView2RuntimeNotFoundException) {
                throw new InvalidOperationException("打开片单需要 Microsoft Edge WebView2 运行时。请安装 Evergreen x64 运行时后再次打开。");
            }
            if (closing) return;
            await Prepare(home);
            if (!closing) { home.View.Source = new Uri(options.Desktop); loaded = true; }
        }
        private async Task Prepare(NativeWindowForm form) {
            await form.View.EnsureCoreWebView2Async(environment);
            var core = form.View.CoreWebView2;
            temp.Track((int)core.BrowserProcessId);
            core.Settings.IsStatusBarEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.Settings.IsZoomControlEnabled = true;
            core.NavigationStarting += delegate(object sender, CoreWebView2NavigationStartingEventArgs e) {
                if (e.Uri == "about:blank") return;
                Uri address;
                if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out address)) { e.Cancel = true; return; }
                if (services.InApp(address)) return;
                e.Cancel = true;
                if ((address.Scheme == Uri.UriSchemeHttps || address.Scheme == Uri.UriSchemeHttp) &&
                    String.IsNullOrEmpty(address.UserInfo) && !address.Fragment.StartsWith("#token=", StringComparison.OrdinalIgnoreCase)) {
                    try { Process.Start(new ProcessStartInfo(address.AbsoluteUri) { UseShellExecute = true }); }
                    catch { MessageBox.Show(form, "请检查 Windows 的默认浏览器设置。", "无法打开原作"); }
                }
                if (form != home) form.BeginInvoke(new Action(form.Close));
            };
            core.NewWindowRequested += async delegate(object sender, CoreWebView2NewWindowRequestedEventArgs e) {
                var deferral = e.GetDeferral();
                NativeWindowForm child = null;
                try {
                    if (closing) { e.Handled = true; return; }
                    child = new NativeWindowForm(icon); child.Show();
                    await Prepare(child);
                    e.NewWindow = child.View.CoreWebView2; e.Handled = true;
                } catch {
                    e.Handled = true;
                    if (child != null) child.Close();
                } finally { deferral.Complete(); }
            };
            core.DocumentTitleChanged += delegate { if (!String.IsNullOrWhiteSpace(core.DocumentTitle)) form.Text = core.DocumentTitle; };
            core.WindowCloseRequested += delegate { form.Close(); };
            form.Ready();
        }
        private void Restore() {
            if (closing) return;
            home.Show(); if (home.WindowState == FormWindowState.Minimized) home.WindowState = FormWindowState.Normal;
            home.Activate(); home.BringToFront();
        }
        private async void Quit() {
            if (closing) return;
            closing = true;
            signals.Stop(); home.Hide();
            if (startup != null) { try { await startup; } catch { } }
            foreach (Form form in Application.OpenForms.Cast<Form>().ToArray()) form.Close();
            try { await Task.Run((Action)services.Stop); }
            finally { tray.Visible = false; ExitThread(); }
        }
        protected override void Dispose(bool disposing) {
            if (disposing) { signals.Dispose(); tray.Dispose(); icon.Dispose(); }
            base.Dispose(disposing);
        }
    }

    internal class NativeWindowForm : Form {
        public readonly WebView2 View;
        private readonly Label loading;
        public NativeWindowForm(Icon icon) {
            Icon = icon; Text = "片单 · 个人视频收藏库";
            var available = Screen.FromPoint(Cursor.Position).WorkingArea;
            StartPosition = FormStartPosition.CenterScreen;
            Size = new Size(Math.Min(1360, available.Width - 32), Math.Min(880, available.Height - 32));
            MinimumSize = new Size(540, 400);
            BackColor = Color.FromArgb(247, 248, 243);
            View = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = BackColor, Visible = true };
            Controls.Add(View);
            loading = new Label { Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter,
                Font = new Font("Microsoft YaHei UI", 15f), ForeColor = Color.FromArgb(37, 77, 65), Text = "正在打开片单…" };
            Controls.Add(loading); loading.BringToFront();
        }
        public void Ready() { loading.Hide(); View.Focus(); }
    }
}
