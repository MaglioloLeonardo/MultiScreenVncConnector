"""Windows launcher, viewer and native integration checks."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_tunnel import app

updater = app.updater


class WindowsLaunch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="VNC Windows & test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "staging"
        (self.work / "new").mkdir(parents=True)
        self.name = "VNC Tunnel Manager.exe"
        (self.root / self.name).write_bytes(b"old")
        (self.work / "new" / self.name).write_bytes(b"new")

    def capture_helper(self):
        plan = updater.Installation(self.root, self.work, [self.name], True)
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"SystemRoot": os.getenv("SystemRoot", "C:/Windows")}), \
                mock.patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
                mock.patch.object(subprocess, "Popen") as start:
            plan.restart()
        return start.call_args.args[0], start.call_args.kwargs["env"]

    def test_windows_installer_passes_paths_as_data(self):
        command, env = self.capture_helper()
        self.assertEqual(Path(command[0]).name, "powershell.exe")
        self.assertNotIn(str(self.root), command[-1])
        self.assertEqual(env["VTM_DEST"], str(self.root / self.name))
        self.assertEqual(env["VTM_NEW"], str(self.work / "new" / self.name))
        self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")

    def test_source_restart_with_spaces(self):
        plan = updater.Installation(self.root, self.work, [], False)
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
                mock.patch.object(subprocess, "Popen") as start:
            plan.restart()
        self.assertEqual(start.call_args.args[0], [sys.executable, str(self.root / updater.ENTRY)])

    def test_windows_uncompressed_cursor_uses_internal_viewer_and_back(self):
        win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.settings = app.Settings(self.root / "settings.json")
        win.settings.data.update(compression={"102": False}, user="tester", show_remote_cursor=True)
        win.job = mock.Mock()
        win.screens = {}
        win._later = win.log = win.render = mock.Mock()
        with mock.patch.object(app, "TIGHTVNC", True), \
                mock.patch.object(app, "find_tool", return_value="tvnviewer.exe"), \
                mock.patch.object(app.system, "file_version", return_value=(2, 8)), \
                mock.patch.object(subprocess, "Popen") as start:
            win._start_screen(102)
            cmd = start.call_args.args[0]
            options = json.loads(cmd[-1])
            self.assertEqual(cmd[-2], "--video")
            self.assertTrue(options["show_remote_cursor"])
            self.assertFalse(options["compressed"])
            self.assertEqual(options["vnc_port"], 6002)
            win.settings.data["show_remote_cursor"] = False
            win._start_screen(102)
            self.assertEqual(start.call_args.args[0][-2], "--video")
            win.settings.data["controls"]["enabled"] = False
            win._start_screen(102)
            cmd = start.call_args.args[0]
            self.assertEqual(cmd[0], "tvnviewer.exe")
            self.assertIn("-port=6002", cmd)

    @unittest.skipUnless(sys.platform == "win32", "Needs Windows PowerShell")
    def test_powershell_replaces_file_in_directory_with_spaces(self):
        command, env = self.capture_helper()
        # Exercise the actual replacement in a temporary directory, intercept the GUI relaunch.
        command[-1] = ("function Start-Process { param($FilePath) "
                       "if ($FilePath -ne $env:VTM_DEST) { throw 'Wrong executable' } }\n" + command[-1])
        subprocess.run(command, env=env, check=True, timeout=45)
        self.assertEqual((self.root / self.name).read_bytes(), b"new")
        self.assertFalse(self.work.exists())

    @unittest.skipUnless(sys.platform == "win32", "Needs Windows process handling")
    def test_winget_timeout_and_cancel_leave_no_blocking_pipe(self):
        for stop in (True, False):
            with mock.patch.object(app.system, "install_command", return_value=["winget"]), \
                    mock.patch.object(subprocess, "Popen") as start:
                proc = start.return_value
                proc.poll.return_value = None
                def wait(timeout):
                    if timeout < 1:
                        raise subprocess.TimeoutExpired("winget", timeout)
                    return 0
                proc.wait.side_effect = wait
                cancel = mock.Mock()
                cancel.is_set.return_value = stop
                result = app.system.install_tool(app.PLINK, mock.Mock(), cancel)
                self.assertIn("cancelled" if stop else "timed out", result)
                self.assertNotEqual(start.call_args.kwargs["stdout"], subprocess.PIPE)
                proc.kill.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "Needs Windows and Tk")
    def test_public_updates_and_window_on_windows(self):
        settings = app.Settings(self.root / "settings.json")
        with mock.patch.object(app, "RUSTDESK_DIR", self.root), \
                mock.patch.object(app, "missing_tools", return_value=[]), \
                mock.patch.object(app.TunnelManagerApp, "_update_worker") as worker, \
                mock.patch.object(app.TunnelManagerApp, "_refresh_viewers"):
            root = app.tk.Tk()
            win = app.TunnelManagerApp(root, settings)
            try:
                ready = app.tk.BooleanVar(root)
                root.after(650, ready.set, True)
                root.wait_variable(ready)
                worker.assert_called_once_with(False)
                win.update_button.invoke()
                worker.assert_called_with(True)
                self.assertEqual(list(win.rows), [102, 103, 104, 105])
                self.assertFalse(win.auto_var.get())
                self.assertTrue(win.update_button.winfo_ismapped())
                win.viewers = {d: () for d in app.DISPLAYS}
                win.viewers[102] = ("alice", "bob")
                win.render()
                self.assertIn("alice, bob", win.rows[102].viewers.cget("text"))
                win.cursor_button.invoke()
                self.assertTrue(win.settings["show_remote_cursor"])
                win.independent_button.invoke()
                self.assertTrue(win.settings["independent_pointers"])
                self.assertTrue(win.cursor_button.instate(["disabled"]))
                self.assertFalse(win.cursor_var.get())
                win.independent_button.invoke()
                self.assertFalse(win.settings["independent_pointers"])
                self.assertTrue(win.cursor_var.get())
            finally:
                win.quit()
