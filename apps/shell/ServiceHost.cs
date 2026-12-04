using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace Piandan {
    internal class ServiceHost {
        private readonly Settings options;
        private readonly JavaScriptSerializer json = new JavaScriptSerializer();
        private Process owned;
        private JobScope job;
        private string session;
        private Uri collector;
        private readonly RunTemp temp;
        public ServiceHost(Settings settings, RunTemp tempScope) { options = settings; temp = tempScope; }
        private string StatePath { get { return Path.Combine(options.Data, "launcher.json"); } }

        public bool InApp(Uri url) {
            if (!String.IsNullOrEmpty(url.UserInfo)) return false;
            string origin = url.GetLeftPart(UriPartial.Authority);
            if (origin.Equals(options.Desktop, StringComparison.OrdinalIgnoreCase) ||
                origin.Equals(options.Inbox, StringComparison.OrdinalIgnoreCase)) return true;
            return collector != null && collector.Scheme == Uri.UriSchemeHttps &&
                origin.Equals(collector.GetLeftPart(UriPartial.Authority), StringComparison.OrdinalIgnoreCase) &&
                url.AbsolutePath.StartsWith("/mobile/", StringComparison.Ordinal);
        }

        private Dictionary<string, object> ReadState() {
            try { return json.Deserialize<Dictionary<string, object>>(File.ReadAllText(StatePath)); }
            catch (IOException) { return null; } catch (ArgumentException) { return null; }
        }
        private static string Field(Dictionary<string, object> map, string key) {
            object value; return map != null && map.TryGetValue(key, out value) ? Convert.ToString(value) : null;
        }
        private Dictionary<string, object> Request(string path, bool post) {
            var req = (HttpWebRequest)WebRequest.Create(options.Desktop + path);
            req.Proxy = null; req.Timeout = 1250; req.ReadWriteTimeout = 1250; req.AllowAutoRedirect = false;
            if (post) { req.Method = "POST"; req.Headers["X-Library-Request"] = "1"; req.ContentLength = 0; }
            using (var response = req.GetResponse())
            using (var r = new StreamReader(response.GetResponseStream())) return json.Deserialize<Dictionary<string, object>>(r.ReadToEnd());
        }
        private bool Healthy() {
            try { var status = Request("/health", false); return status.ContainsKey("ok") && status.ContainsKey("last_seq") && object.Equals(status["ok"], true); }
            catch (WebException) { return false; } catch (ArgumentException) { return false; }
        }
        private void FindCollector() {
            string value = Field(Request("/api/collection-entry", true), "url");
            if (!Uri.TryCreate(value, UriKind.Absolute, out collector)) throw new InvalidDataException("无法识别已配置的收件箱地址。");
        }
        private void RequestStop(string targetSession) {
            if (String.IsNullOrEmpty(targetSession) || Field(ReadState(), "session") != targetSession) return;
            File.WriteAllText(Path.Combine(options.Data, "stop.request"), targetSession, new UTF8Encoding(false));
            var clock = Stopwatch.StartNew();
            while (clock.Elapsed.TotalSeconds < 15 && Field(ReadState(), "session") == targetSession) Thread.Sleep(110);
            if (Field(ReadState(), "session") == targetSession) throw new IOException("已有收藏库仍在退出，请稍后再打开片单。");
        }
        public void Start() {
            Directory.CreateDirectory(options.Data);
            var state = ReadState();
            if (Healthy()) {
                if (Field(state, "url") != options.Desktop || String.IsNullOrEmpty(Field(state, "session")))
                    throw new IOException("电脑端口已由另一服务占用。请关闭冲突的程序后重试。");
                FindCollector();
                bool lan = String.Equals(Field(state, "lan"), "True", StringComparison.OrdinalIgnoreCase);
                if (lan || collector.Scheme == Uri.UriSchemeHttps) return;
                RequestStop(Field(state, "session"));
            }
            var python = Path.Combine(options.Bundle, "runtime", "python.exe");
            var project = Path.Combine(options.Bundle, "project");
            if (!File.Exists(python) || !File.Exists(Path.Combine(project, "start.py"))) throw new FileNotFoundException("应用文件不完整，请从完整的片单发行目录打开。");
            var arg = "-B start.py --lan --no-browser --data-dir \"" + options.Data + "\" --desktop-port " + options.DesktopPort + " --inbox-port " + options.InboxPort;
            var info = new ProcessStartInfo(python, arg) { WorkingDirectory = project, UseShellExecute = false, CreateNoWindow = true };
            info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            try {
                owned = Process.Start(info);
                temp.Track(owned.Id);
                job = JobScope.Attach(owned);
                var clock = Stopwatch.StartNew();
                while (clock.Elapsed.TotalSeconds < 24) {
                    if (owned.HasExited) throw new IOException("收藏库服务启动失败，请检查端口或查看数据目录的 service.log。");
                    state = ReadState();
                    if (Field(state, "url") == options.Desktop && Healthy()) {
                        session = Field(state, "session"); FindCollector(); return;
                    }
                    Thread.Sleep(120);
                }
                throw new IOException("等待本机收藏库超时，请检查数据目录权限。");
            } catch { if (owned != null) Stop(); throw; }
        }
        public void Stop() {
            if (owned == null) return;
            try {
                if (!owned.HasExited) {
                    if (!String.IsNullOrEmpty(session)) RequestStop(session);
                    if (!owned.WaitForExit(2500) && job == null) owned.Kill();
                }
            } catch (IOException) { }
            finally {
                if (job != null) job.Dispose();
                owned.Dispose(); owned = null;
            }
        }
    }
}
