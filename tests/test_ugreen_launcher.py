import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from apps.desktop import ugreen_launcher as launcher


class UgreenLauncherTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory(prefix="ugreen-launcher-")
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.executable = self.root / "UGREEN_Nas.exe"
        self.executable.touch()
        self.launcher = launcher.UgreenLauncher(self.executable)

    @staticmethod
    def background_process():
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("test", 0.35)
        return process

    def test_exact_executable_must_run_in_the_current_session(self):
        wrong_session, wrong_file, right = (os.getpid() + offset for offset in (1, 2, 3))
        sessions = {os.getpid(): 1, wrong_session: 2, wrong_file: 1, right: 1}
        paths = {wrong_file: self.root / "wrong" / self.executable.name, right: self.executable}
        with mock.patch.object(launcher, "kernel_functions", return_value=object()), \
                mock.patch.object(launcher, "matching_pids", return_value=[wrong_session, wrong_file, right]), \
                mock.patch.object(launcher, "session_id", side_effect=lambda _, pid: sessions[pid]), \
                mock.patch.object(launcher, "process_image", side_effect=lambda _, pid: paths[pid]) as image:
            self.assertTrue(launcher.running_in_session(self.executable))
            self.assertEqual([call.args[1] for call in image.call_args_list], [wrong_file, right])
            paths[right] = paths[wrong_file]
            self.assertFalse(launcher.running_in_session(self.executable))

    def test_running_client_is_not_opened_again(self):
        with mock.patch.object(launcher, "running_in_session", return_value=True) as detect, \
                mock.patch.object(launcher, "launch_hidden") as start:
            self.assertEqual(self.launcher.ensure_running(), "running")
        detect.assert_called_once_with(self.executable.resolve())
        start.assert_not_called()

    def test_concurrent_deliveries_start_only_one_process(self):
        with mock.patch.object(launcher, "running_in_session", return_value=False), \
                mock.patch.object(launcher, "launch_hidden", return_value=self.background_process()) as start, \
                ThreadPoolExecutor(max_workers=5) as workers:
            results = list(workers.map(lambda _: self.launcher.ensure_running(), range(8)))
        self.assertEqual(results.count("started"), 1)
        self.assertEqual(results.count("running"), 7)
        start.assert_called_once()

    def test_failure_is_reported_and_later_delivery_can_retry(self):
        with mock.patch.object(launcher, "running_in_session", return_value=False), \
                mock.patch.object(launcher, "launch_hidden",
                                  side_effect=[OSError(5, "access denied"), self.background_process()]):
            with self.assertRaisesRegex(OSError, "无法在后台启动"):
                self.launcher.ensure_running()
            self.assertEqual(self.launcher.ensure_running(), "started")

    def test_quick_exit_requires_a_replacement_process(self):
        process = mock.Mock()
        process.wait.return_value = 7
        with mock.patch.object(launcher, "running_in_session", return_value=False), \
                mock.patch.object(launcher, "launch_hidden", return_value=process):
            with self.assertRaisesRegex(OSError, "退出码 7"):
                self.launcher.ensure_running()
        with mock.patch.object(launcher, "running_in_session", side_effect=[False, True]), \
                mock.patch.object(launcher, "launch_hidden", return_value=process):
            self.assertEqual(self.launcher.ensure_running(), "running")

    def test_missing_configured_file_is_reported_before_launched(self):
        self.executable.unlink()
        with mock.patch.object(launcher, "launch_hidden") as start:
            with self.assertRaisesRegex(OSError, "找不到"):
                self.launcher.ensure_running()
        start.assert_not_called()

    def test_launch_hides_window_and_only_requests_breakaway_in_a_job(self):
        profile_temp = self.root / "Temp"
        profile_temp.mkdir()
        replacements = {
            "STARTUPINFO": lambda: SimpleNamespace(dwFlags=0, wShowWindow=-1),
            "STARTF_USESHOWWINDOW": 1,
            "SW_HIDE": 0,
            "CREATE_NO_WINDOW": 0x08000000,
            "CREATE_BREAKAWAY_FROM_JOB": 0x01000000,
        }
        environment = {"LOCALAPPDATA": str(self.root), "TEMP": "piandan-job", "TMP": "piandan-job",
                       "TMPDIR": "piandan-job", "KEEP": "unchanged"}
        with mock.patch.multiple(subprocess, create=True, **replacements), \
                mock.patch.dict(os.environ, environment), \
                mock.patch.object(launcher, "in_job", side_effect=[False, True]), \
                mock.patch.object(subprocess, "Popen") as popen:
            launcher.launch_hidden(self.executable)
            launcher.launch_hidden(self.executable)
        first, second = [call.kwargs for call in popen.call_args_list]
        self.assertEqual(first["creationflags"], 0x08000000)
        self.assertEqual(second["creationflags"], 0x09000000)
        self.assertEqual(first["startupinfo"].dwFlags, 1)
        self.assertEqual(first["startupinfo"].wShowWindow, 0)
        self.assertEqual(first["cwd"], str(self.root))
        self.assertEqual(first["env"]["TEMP"], str(profile_temp))
        self.assertEqual(first["env"]["TMP"], str(profile_temp))
        self.assertNotIn("TMPDIR", first["env"])
        self.assertEqual(first["env"]["KEEP"], "unchanged")

    @unittest.skipUnless(os.name == "nt", "Uses Windows process enumeration")
    def test_native_process_lookup_can_find_the_current_test_process(self):
        self.assertTrue(launcher.running_in_session(Path(sys.executable).resolve()))
        self.assertIsInstance(launcher.in_job(), bool)


if __name__ == "__main__":
    unittest.main()
