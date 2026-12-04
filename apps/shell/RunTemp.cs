using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Threading;

namespace Piandan {
    internal sealed class RunTemp : IDisposable {
        const string Prefix = "piandan-gui-";
        const string OwnerFile = ".piandan-owner";
        readonly string parent, path, data, marker;
        readonly IDictionary<string,string> previous = new Dictionary<string,string>();
        readonly HashSet<int> processes = new HashSet<int>();
        public RunTemp(string dataRoot, string dataKey) {
            data = dataRoot;
            marker = "Piandan.Desktop.Temp.1/" + dataKey;
            path = Path.GetFullPath(Path.Combine(Path.GetTempPath(), Prefix + Guid.NewGuid().ToString("N")));
            parent = Path.GetDirectoryName(path);
            Directory.CreateDirectory(path);
            File.WriteAllLines(Path.Combine(path, OwnerFile), new[] { marker });
            Track(Process.GetCurrentProcess().Id);
            foreach (string key in new[] {"TEMP", "TMP", "TMPDIR"}) {
                previous[key] = Environment.GetEnvironmentVariable(key);
                Environment.SetEnvironmentVariable(key, path);
            }
            foreach (string old in Directory.GetDirectories(parent, Prefix + "*")) {
                if (old.Equals(path, StringComparison.OrdinalIgnoreCase)) continue;
                try {
                    if (!Owned(old) || DateTime.UtcNow - Directory.GetCreationTimeUtc(old) < TimeSpan.FromMinutes(10)) continue;
                    string[] stamps = File.ReadAllLines(Path.Combine(old, OwnerFile)).Skip(1).ToArray();
                    if (stamps.Length > 0 && stamps.All(Exited)) Remove(old);
                } catch (IOException) { } catch (UnauthorizedAccessException) { }
            }
        }
        public void Track(int pid) {
            lock (processes) {
                if (processes.Contains(pid)) return;
                using (Process p = Process.GetProcessById(pid)) {
                    File.AppendAllText(Path.Combine(path, OwnerFile), pid + " " + p.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture) + Environment.NewLine);
                    processes.Add(pid);
                }
            }
        }
        static bool Exited(string stamp) {
            string[] f = stamp.Split(' '); int pid; long ticks;
            if (f.Length != 2 || !int.TryParse(f[0], out pid) || !long.TryParse(f[1], out ticks)) return false;
            try { using (var p = Process.GetProcessById(pid)) return p.HasExited || p.StartTime.ToUniversalTime().Ticks != ticks; }
            catch (ArgumentException) { return true; } catch (InvalidOperationException) { return true; }
            catch (System.ComponentModel.Win32Exception) { return false; }
        }
        static bool IsLink(string p) { return (File.GetAttributes(p) & FileAttributes.ReparsePoint) != 0; }
        bool Owned(string candidate) {
            string full = Path.GetFullPath(candidate);
            if (!String.Equals(Path.GetDirectoryName(full), parent, StringComparison.OrdinalIgnoreCase) || IsLink(full)) return false;
            string name = Path.GetFileName(full); Guid guid;
            if (!name.StartsWith(Prefix, StringComparison.Ordinal) || !Guid.TryParseExact(name.Substring(Prefix.Length), "N", out guid)) return false;
            string file = Path.Combine(full, OwnerFile);
            return File.Exists(file) && !IsLink(file) && File.ReadLines(file).FirstOrDefault() == marker;
        }
        static void RemoveEntry(string entry) {
            if (IsLink(entry)) throw new IOException("目录中有链接，需要保留。");
            if (!Directory.Exists(entry)) { File.Delete(entry); return; }
            foreach (string child in Directory.GetFileSystemEntries(entry)) RemoveEntry(child);
            Directory.Delete(entry, false);
        }
        void Remove(string dir) {
            if (!Owned(dir)) return;
            foreach (string entry in Directory.GetFileSystemEntries(dir)) {
                if (Path.GetFileName(entry) != OwnerFile) RemoveEntry(entry);
            }
            File.Delete(Path.Combine(dir, OwnerFile)); Directory.Delete(dir, false);
        }
        public void Dispose() {
            foreach (var pair in previous) Environment.SetEnvironmentVariable(pair.Key, pair.Value);
            for (int i=0; i<10 && Directory.Exists(path); i++) {
                try { Remove(path); return; }
                catch (IOException) { Thread.Sleep(200); } catch (UnauthorizedAccessException) { Thread.Sleep(200); }
            }
            if (Directory.Exists(path)) {
                try { File.AppendAllText(Path.Combine(data, "shell.log"), DateTime.Now.ToString("u") + " 暂存目录将在后续启动时复核：" + path + Environment.NewLine); }
                catch (IOException) { } catch (UnauthorizedAccessException) { }
            }
        }
    }
}
