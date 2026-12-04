using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace Piandan {
    // Windows closes this scope even after an unexpected shell exit.
    internal sealed class JobScope : IDisposable {
        private SafeFileHandle handle;
        [StructLayout(LayoutKind.Sequential)] struct Limits {
            public long ProcessTime, JobTime;
            public uint Flags;
            public UIntPtr MinSet, MaxSet;
            public uint MaxProcesses;
            public UIntPtr Affinity;
            public uint Priority, Scheduling;
        }
        [StructLayout(LayoutKind.Sequential)] struct Extended {
            public Limits Basic;
            public ulong OpRead, OpWrite, OpOther, BytesRead, BytesWrite, BytesOther;
            public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
        }
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern SafeFileHandle CreateJobObject(IntPtr security, string name);
        [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(SafeFileHandle job, int info, ref Extended data, int length);
        [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(SafeFileHandle job, IntPtr proc);
        public static JobScope Attach(Process proc) {
            SafeFileHandle h = CreateJobObject(IntPtr.Zero, null);
            // Tray services remain owned by this scope. The NAS client can explicitly leave it to finish syncing.
            const uint KillOnJobClose = 0x2000, AllowExplicitBreakaway = 0x0800;
            var limits = new Extended(); limits.Basic.Flags = KillOnJobClose | AllowExplicitBreakaway;
            if (h.IsInvalid || !SetInformationJobObject(h, 9, ref limits, Marshal.SizeOf(typeof(Extended))) || !AssignProcessToJobObject(h, proc.Handle)) { h.Dispose(); return null; }
            return new JobScope {handle=h};
        }
        public void Dispose() { handle.Dispose(); }
    }
}
