"""Offline GitHub, update installation and restart policy tests."""
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from test_tunnel import app

updater = app.updater


class Updates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.target = self.root / updater.ENTRY
        self.target.write_text("# previous version")
        self.window = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        self.window.settings = app.Settings(self.root / "settings.json")
        self.window.master = mock.Mock()
        self.window.master.grab_current.return_value = None
        self.window.update_button = mock.Mock()
        self.window.closing = self.window.updating = False
        self.window.log = mock.Mock()
        self.window._ask_update = mock.Mock(return_value="later")
        self.update = updater.Update("1.2.3", "/archive/" + "a" * 40 + ".zip")

    def test_skip_is_specific_and_manual_check_ignores_it(self):
        win = self.window
        win._update_ready(False, self.update, "")
        win._ask_update.return_value = "skip"
        win._update_ready(False, self.update, "")
        self.assertEqual(win._ask_update.call_count, 2)
        win.settings = app.Settings(win.settings.path)
        self.assertEqual(win.settings["skip_version"], "1.2.3")
        win._update_ready(False, self.update, "")
        self.assertEqual(win._ask_update.call_count, 2)
        win._ask_update.return_value = "install"
        win._update_worker = mock.Mock()
        win._update_ready(True, self.update, "")
        win._update_worker.assert_called_once_with(True, self.update)
        win._update_ready(False, updater.Update("1.2.4", "/new"), "")
        win._ask_update.assert_called_with("1.2.4")

    def test_startup_and_button_check_immediately_without_credentials(self):
        win = self.window
        with mock.patch.object(app.simpledialog, "askstring") as ask, \
                mock.patch.object(win, "_update_worker") as worker:
            win.check_updates(manual=False)
            win.check_updates()
            win.updating = True
            win.check_updates()
            self.assertEqual(worker.call_args_list, [mock.call(False), mock.call(True)])
            ask.assert_not_called()

    def test_previous_github_credential_is_ignored_and_dropped_on_save(self):
        path = self.window.settings.path
        path.write_text(json.dumps({"github_token": "old-value", "skip_version": "2.1.0",
                                    "passwords": {"alice": "encrypted"}, "auto_reconnect": True}))
        with mock.patch.object(app.system, "decrypt") as decrypt:
            settings = app.Settings(path)
            self.assertNotIn("github_token", settings.data)
            settings.save()
            decrypt.assert_not_called()
        data = json.loads(path.read_text())
        self.assertNotIn("github_token", data)
        self.assertEqual(data["passwords"], {"alice": "encrypted"})
        self.assertEqual(data["skip_version"], "2.1.0")
        self.assertTrue(data["auto_reconnect"])

    def test_already_current_and_older_versions(self):
        for v in ("1.0.0", "0.9.9"):
            with mock.patch.object(updater, "VERSION", "1.0.0"), \
                    mock.patch.object(updater, "metadata", return_value={"tag_name": "v" + v}):
                self.assertIsNone(updater.latest(frozen=True))
        self.assertGreater(updater.version_number("v1.10.0"), updater.version_number("1.9.9"))

    def test_existing_two_part_github_tag(self):
        self.assertEqual(updater.version_number("v2.0"), (2, 0, 0))
        with mock.patch.object(updater, "VERSION", "2.1.0"), \
                mock.patch.object(updater, "metadata", return_value={"tag_name": "v2.0"}):
            self.assertIsNone(updater.latest(frozen=True))
        with self.assertRaises(updater.UpdateError):
            updater.version_number("v2.1-rc1")

    def test_public_requests_have_no_credentials_even_with_environment_tokens(self):
        base = "https://api.github.com/repos/MaglioloLeonardo/MultiScreenVncConnector"
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ignored", "GITHUB_TOKEN": "ignored"}), \
                mock.patch.object(updater, "build_opener") as opener:
            for path in ("/git/ref/heads/main", "/contents/version.py?ref=abc", "/archive/abc.zip",
                         "/releases/latest", "/releases/download/v2.1.3/vnc-tunnel-manager"):
                updater.request(path)
                req = opener.return_value.open.call_args.args[0]
                site = updater.WEB if path.startswith(("/archive/", "/releases/download/")) else base
                self.assertEqual(req.full_url, site + path)
                self.assertIsNone(req.get_header("Authorization"))
                self.assertIsNone(req.get_header("Cookie"))
        redirect = updater.GithubRedirect()
        follow = redirect.redirect_request(req, None, 302, "", {}, "https://codeload.github.com/download")
        self.assertIsNone(follow.get_header("Authorization"))
        for url in ("http://codeload.github.com/file", "https://example.com/file"):
            with self.assertRaises(updater.UpdateError):
                redirect.redirect_request(req, None, 302, "", {}, url)

    def test_github_errors_never_prompt_for_credentials_and_allow_retry(self):
        win = self.window
        for code in (401, 403, 404, 429):
            with mock.patch.object(updater, "build_opener") as opener, \
                    mock.patch.object(app.messagebox, "showerror") as error, \
                    mock.patch.object(app.simpledialog, "askstring") as ask:
                opener.return_value.open.side_effect = updater.HTTPError(updater.API, code, "test", {}, None)
                with self.assertRaises(updater.UpdateError) as failed:
                    updater.latest(frozen=True)
                win._update_ready(True, None, str(failed.exception))
                self.assertNotIn("token", error.call_args.args[1].lower())
                ask.assert_not_called()
                self.assertFalse(win.updating)
                win.update_button.configure.assert_any_call(state="normal", text="Update…")

    def archive(self, **extra):
        f = io.BytesIO()
        with zipfile.ZipFile(f, "w") as z:
            for name in updater.REQUIRED:
                data = (Path(app.__file__).parent / name).read_bytes()
                if name == "version.py":
                    data = b'VERSION = "1.2.3"\n'
                z.writestr("source/" + name, data)
            for name, value in extra.items():
                z.writestr("source/" + name, value)
        f.seek(0)
        return f

    def test_pinned_source_update_starts_and_preserves_local_data(self):
        sha = "a" * 40
        win = self.window
        win.settings["names"] = {"102": "Office", "101": "Legacy"}
        win.settings["auto_reconnect"] = True
        win.settings["host_keys"] = {"test": "test-key"}
        win.settings["server"] = {"host": "example.com"}
        win.settings["compression"] = {"103": False}
        before = win.settings.path.read_bytes()
        (self.root / "connection.json").write_text("private")
        archive = self.archive(**{"connection.json": "wrong", "settings.json": "{}",
                                  "linux/tools/plink": "new", "../stray": "ignored",
                                  "server_passwords.py": "ignored", ".venv/bin/python": "ignored"})
        replies = [io.BytesIO(json.dumps({"object": {"sha": sha}}).encode()), io.BytesIO(b'VERSION = "1.2.3"'), archive]
        with mock.patch.object(updater, "VERSION", "1.0.0"), \
                mock.patch.object(updater, "request", side_effect=replies) as request:
            update = updater.latest(frozen=False)
            plan = updater.prepare(update, self.target)
        self.assertEqual(request.call_args_list, [
            mock.call("/git/ref/heads/main"),
            mock.call("/contents/version.py?ref=" + sha, "application/vnd.github.raw+json"),
            mock.call("/archive/" + sha + ".zip", "application/octet-stream"),
        ])
        self.assertEqual(self.target.read_text(), "# previous version")
        with mock.patch.object(updater.os, "execv") as restart, \
                mock.patch.object(updater.subprocess, "Popen") as launch:
            plan.restart()
        args = launch.call_args.args[0] if os.name == "nt" else restart.call_args.args[1]
        self.assertEqual(args[-1], str(self.target))
        self.assertFalse(plan.work.exists())
        self.assertEqual((self.root / "connection.json").read_text(), "private")
        self.assertEqual(win.settings.path.read_bytes(), before)
        self.assertEqual(app.Settings(win.settings.path).data, win.settings.data)
        self.assertFalse((self.root / "stray").exists())
        self.assertFalse((self.root / "server_passwords.py").exists())
        self.assertFalse((self.root / ".venv").exists())
        self.assertEqual(updater.source_version((self.root / "version.py").read_bytes()), "1.2.3")
        if os.name == "posix":
            self.assertTrue(os.access(self.root / "linux/tools/plink", os.X_OK))

    def test_failed_probe_cannot_change_existing_program(self):
        with mock.patch.object(updater, "request", return_value=self.archive()), \
                mock.patch.object(updater.subprocess, "run", return_value=mock.Mock(returncode=1)), \
                self.assertRaises(updater.UpdateError):
            updater.prepare(self.update, self.target)
        self.assertEqual(list(self.root.iterdir()), [self.target])
        self.assertEqual(self.target.read_text(), "# previous version")

    def test_interrupted_replacement_rolls_back_old_files_and_removes_new_ones(self):
        (self.root / "drawing.py").write_text("old")
        with mock.patch.object(updater, "request", return_value=self.archive()):
            plan = updater.prepare(self.update, self.target)
        (plan.work / "new" / plan.files[-1]).unlink()
        with self.assertRaises(OSError):
            plan.replace()
        self.assertEqual((self.root / "drawing.py").read_text(), "old")
        self.assertFalse((self.root / "video_window.py").exists())
        self.assertEqual(self.target.read_text(), "# previous version")

    def test_release_asset_selection_and_integrity(self):
        digest = hashlib.sha256(b"program").hexdigest()
        assets = [{"name": name, "id": index, "state": "uploaded", "size": 7, "digest": "sha256:" + digest}
                  for index, name in enumerate(("vnc-tunnel-manager", "VNC.Tunnel.Manager.exe"), 1)]
        with mock.patch.object(updater, "metadata", return_value={"tag_name": "v2.0.0", "assets": assets}), \
                mock.patch.object(updater, "VERSION", "1.0.0"):
            for platform, index in (("linux", 1), ("win32", 2)):
                with mock.patch.object(updater.sys, "platform", platform):
                    release = updater.latest(frozen=True)
                self.assertEqual(release.path, "/releases/download/v2.0.0/" + assets[index - 1]["name"])
        with mock.patch.object(updater, "request", return_value=io.BytesIO(b"corrupt")), \
                self.assertRaises(updater.UpdateError):
            updater.prepare(release, self.target)
        self.assertEqual(self.target.read_text(), "# previous version")

    def test_progress_with_known_and_unknown_lengths_and_incomplete_body(self):
        for size in (0, 130000, 135000):
            data = io.BytesIO(b"x" * 130000)
            data.headers = {"Content-Length": str(size)} if size else {}
            progress = mock.Mock()
            with mock.patch.object(updater, "request", return_value=data):
                if size > 130000:
                    with self.assertRaises(updater.UpdateError):
                        updater.prepare(self.update, self.target, progress=progress)
                    self.assertEqual(self.target.read_text(), "# previous version")
                    self.assertFalse(list(self.root.glob(".vtm-update-*")))
                else:
                    updater.download(self.update, self.root / str(size), progress)
            progress.assert_any_call("Downloading", 65536, size)
            progress.assert_called_with("Downloading", 130000, size)

    def test_cancel_during_transfer_discards_partial_file(self):
        job = updater.UpdateJob(self.update)
        def progress(stage, received=0, total=0):
            if received:
                job.cancel()
            job.report(stage, received, total)
        with mock.patch.object(updater, "request", return_value=self.archive()), \
                self.assertRaisesRegex(updater.UpdateError, "cancelled"):
            updater.prepare(self.update, self.target, progress=progress)
        self.assertEqual(list(self.root.iterdir()), [self.target])
        self.assertEqual(self.target.read_text(), "# previous version")

    def test_stalled_worker_is_released_and_late_install_is_discarded(self):
        win = self.window
        job = win.updating = updater.UpdateJob(self.update)
        win._hide_progress = mock.Mock()
        start = threading.Event()
        release = threading.Event()
        work = self.root / "download"
        work.mkdir()
        def slow(*args, **kwargs):
            start.set()
            release.wait(5)
            return updater.Installation(self.root, work, [], False)
        with mock.patch.object(updater, "prepare", side_effect=slow), \
                mock.patch.object(app.messagebox, "showerror") as error:
            thread = threading.Thread(target=job.run)
            thread.start()
            try:
                self.assertTrue(start.wait(2))
                job.report("Downloading", 42, 100)
                with mock.patch.object(updater.time, "monotonic", return_value=job.status[3] + 1):
                    win._poll_update(job, True)
                self.assertFalse(win.updating)
                error.assert_called_once()
            finally:
                release.set()
                thread.join(2)
        self.assertTrue(job.done.is_set())
        self.assertIsNone(job.result)
        self.assertFalse(work.exists())

    def test_worker_deadline_and_failure_during_startup_check(self):
        job = updater.UpdateJob(self.update)
        with mock.patch.object(updater, "prepare", side_effect=updater.subprocess.TimeoutExpired("probe", 60)):
            job.run()
        self.assertTrue(job.done.is_set())
        self.assertIn("did not start", job.error)
        job.report("Downloading", 80, 100)
        with mock.patch.object(updater.time, "monotonic", return_value=job.started + 901):
            job.report("Downloading", 81, 100)
            self.assertTrue(job.timed_out())

    def test_completed_check_never_waits_forever_for_setup_dialog(self):
        win = self.window
        job = win.updating = updater.UpdateJob()
        job.result = self.update
        job.done.set()
        win._hide_progress = win._show_progress = win._fit = win._later = mock.Mock()
        win.update_panel = mock.Mock()
        win.master.tk.call.return_value = ".setup"
        win._poll_update(job, True)
        with mock.patch.object(updater.time, "monotonic", return_value=job.status[3] + 1):
            win._poll_update(job, True)
        self.assertFalse(win.updating)
        win._ask_update.assert_not_called()
        win.update_button.configure.assert_any_call(state="normal", text="Update…")

    def test_setup_failure_always_releases_the_install_button(self):
        setup = app.SetupWindow.__new__(app.SetupWindow)
        setup.stop_install = threading.Event()
        setup.messages = app.queue.Queue()
        with mock.patch.object(app.system, "install_tool", create=True, side_effect=OSError("test")):
            setup._install_worker([app.PLINK])
        self.assertEqual(setup.messages.get_nowait()[0], "text")
        kind, errors = setup.messages.get_nowait()
        self.assertEqual(kind, "done")
        self.assertIn("OSError", errors[0])

    def test_previous_preferences_override_new_defaults(self):
        settings = self.window.settings
        self.assertFalse(settings["auto_reconnect"])
        settings.path.write_text('{"auto_reconnect":true,"fit":false,"names":{"102":"Second"},"user":"tester"}')
        restored = app.Settings(settings.path)
        self.assertTrue(restored["auto_reconnect"])
        self.assertEqual(restored["names"]["102"], "Second")
        self.assertFalse(restored["fit"] or restored["show_remote_cursor"])
        self.assertEqual(restored["skip_version"], "")
