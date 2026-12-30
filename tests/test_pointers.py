"""Independent mouse input, including a real plink to a dummy server on loopback."""
import io
import json
import queue
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pointer_session as ps
from test_tunnel import app, FakeSSHServer, PLINK
from video_window import VideoOptions, VideoWindow, find_screen_script, video_script


class Manager(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.win = win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
        win.settings = app.Settings(Path(temp.name) / "settings.json")
        win.settings.data.update(user="tester", host_keys={app.host_id(): "pinned"})
        win.sessions = {d: SimpleNamespace(plink="plink", endpoint=("127.0.0.1", 42022)) for d in (102, 103)}
        win.master = win.job = win.log = win.render = win._later = mock.Mock()
        win.screens = {}
        win._screen = win.sessions.get
        win._reopen = mock.Mock()
        win.independent_var, win.cursor_var, win.cursor_button = mock.Mock(), mock.Mock(), mock.Mock()

    def test_defaults_and_upgrades(self):
        settings = self.win.settings
        self.assertFalse(settings["auto_reconnect"])
        self.assertFalse(settings["independent_pointers"])
        settings.path.write_text('{"auto_reconnect":true, "names":{"102":"Lab"}}')
        saved = app.Settings(settings.path)
        self.assertTrue(saved["auto_reconnect"])
        self.assertFalse(saved["independent_pointers"])
        self.assertEqual(saved["names"]["102"], "Lab")

    def test_click_reopens_both_viewers_and_restores_shared_cursor(self):
        win = self.win
        win.settings.data["show_remote_cursor"] = True
        with mock.patch.object(app, "video_libraries_missing", return_value=False):
            for on in (True, False):
                win.independent_var.get.return_value = on
                win._independent_changed()
                win._reopen.assert_called_with([102, 103])
                self.assertEqual(app.Settings(win.settings.path)["independent_pointers"], on)
                self.assertTrue(win.settings["show_remote_cursor"])
                win.cursor_var.set.assert_called_with(not on)
                win.cursor_button.state.assert_called_with(["disabled" if on else "!disabled"])

    def test_uses_same_ssh_route_with_and_without_hevc_on_windows(self):
        win = self.win
        win.settings.data.update(independent_pointers=True, compression={"102": False})
        with mock.patch.object(app, "TIGHTVNC", True), mock.patch.object(subprocess, "Popen") as start:
            for d in (102, 103):
                win._start_screen(d)
                cmd = start.call_args.args[0]
                self.assertEqual(cmd[-2], "--video")
                opts = json.loads(cmd[-1])
                self.assertEqual(opts["compressed"], d == 103)
                self.assertTrue(opts["independent_pointers"])
                self.assertEqual((opts["host"], opts["port"], opts["host_key"]), ("127.0.0.1", 42022, "pinned"))
                self.assertNotIn(app.SERVER.password, cmd[-1])

    def test_external_tunnel_cannot_be_used_for_independent_mouse(self):
        win = self.win
        win.sessions = {}
        win.independent_var.get.return_value = True
        with mock.patch.object(app.messagebox, "showerror") as warning:
            win._independent_changed()
            warning.assert_called_once()
            win._reopen.assert_not_called()
            self.assertFalse(win.settings["independent_pointers"])

    def test_requires_host_key(self):
        with mock.patch.object(subprocess, "Popen") as start, self.assertRaises(OSError):
            app.RemoteCommand({"host_key": ""}, "script", "tester", duplex=True)
        start.assert_not_called()


class Protocol(unittest.TestCase):
    key = "123456abcdef"

    def test_command_is_quoted_and_requires_no_ffmpeg(self):
        prefix = find_screen_script(102, 6002, pointer=True)
        for view in (False, True):
            script = ps.command(prefix, "alice", self.key, view)
            self.assertNotIn("ffmpeg", script)
            self.assertIn("6002", script)
            self.assertTrue(script.endswith(" -" if view else " VTM-123456abcdef-alice"))
            self.assertLess(len(subprocess.list2cmdline([script])), 30000)
            if sys.platform == "linux":
                subprocess.run(["sh", "-n", "-c", script], check=True)
        with self.assertRaises(ValueError):
            ps.command(prefix, "a; echo no", self.key, False)

    def test_own_pointer_hidden_even_when_peers_share_one_login(self):
        rows = [[self.key, "alice", 3, 5, 0], ["aaaaaaaaaaaa", "alice", 7, 9, 1]]
        self.assertEqual(ps.parse(json.dumps(rows), self.key), [tuple(rows[1])])
        for bad in (["bad", "alice", 0, 0, 0], [self.key, "a\nb", 0, 0, 0], [self.key, "a", -1, 0, 0]):
            with self.assertRaises(ValueError):
                ps.parse(json.dumps([bad]), self.key)

    def test_access_denied_can_only_retry_a_configured_owner_once(self):
        opts = VideoOptions(102, 6002, "", user="alice", users=("alice", "bob"))
        for owner, expected in (("bob", ["alice", "bob"]), ("root", ["alice"])):
            remote = mock.Mock()
            remote.messages.return_value = ["VTM:denied " + owner]
            remote.stdout = io.BytesIO()
            remote.explain.return_value = ""
            start, post = mock.Mock(return_value=remote), mock.Mock()
            session = ps.PointerSession(opts, start, post)
            session._run("", opts.user)
            self.assertEqual([call.args[1] for call in start.call_args_list], expected)
            self.assertEqual(post.call_args.args[0], "pointer_error")
            self.assertTrue(session.stopped.is_set())

    def test_timeout_disables_input_and_closes_link(self):
        post = mock.Mock()
        session = ps.PointerSession(VideoOptions(102, 6002, ""), None, post)
        session.remote = mock.Mock()
        session.ready = True
        session.check()
        session.check()
        session.remote.close.assert_called_once()
        post.assert_called_once()
        self.assertFalse(session.ready)


@unittest.skipIf(app.video_libraries_missing(), "PyAV and pygame-ce required")
class Viewer(unittest.TestCase):
    def window(self, independent=True, view_only=False):
        opts = VideoOptions(102, 6002, "", independent_pointers=independent, view_only=view_only,
                            show_remote_cursor=True, user="alice")
        win = VideoWindow(opts, 6002, None)
        win.width, win.height = 800, 600
        win.rfb, win.pointer_session = mock.Mock(), mock.Mock()
        win.view = (10, 20, 400, 300)
        return win

    def test_scaled_drag_wheel_and_focus_loss_do_not_touch_vnc(self):
        win = self.window()
        pg = win.pg
        win.on_input(pg.event.Event(pg.MOUSEBUTTONDOWN, button=1, pos=(110, 120)))
        win.point((160, 170))
        win.on_input(pg.event.Event(pg.MOUSEWHEEL, x=0, y=1))
        win.on_input(pg.event.Event(pg.WINDOWFOCUSLOST))
        self.assertEqual(win.pointer_session.send.call_args_list, [
            mock.call(200, 200, 1), mock.call(300, 300, 1), mock.call(300, 300, 9),
            mock.call(300, 300, 1), mock.call(300, 300, 0)])
        self.assertIn("-draw_mouse 0", video_script(win.options, 6002, 800, 600))
        win.pointer_session = None
        win.point((160, 170))
        win.wheel(1, 8, 16)
        win.rfb.pointer.assert_not_called()

    def test_view_only_and_shared_input(self):
        for independent in (False, True):
            win = self.window(independent, view_only=True)
            win.point((120, 110))
            win.wheel(1, 8, 16)
            win.pointer_session.send.assert_not_called()
            win.rfb.pointer.assert_not_called()
        win = self.window(False)
        win.point((110, 120))
        win.rfb.pointer.assert_called_once_with(200, 200, 0)

    def test_render_two_peers_and_failure_on_static_frame(self):
        win = self.window()
        pg = win.pg
        pg.display.init()
        pg.font.init()
        self.addCleanup(pg.quit)
        win.screen = pg.display.set_mode((400, 300), pg.HIDDEN)
        win.label_font = pg.font.Font(None, 18)
        win.message = None
        win.rfb.images = None
        win.on_message("peers", [("111111111111", "amy", 200, 200, 1), ("222222222222", "bob", 600, 400, 0)])
        win.paint()
        self.assertNotEqual(win.screen.get_at((102, 105)), win.screen.get_at((302, 205)))
        win.on_message("pointer_error", ps.UNAVAILABLE)
        self.assertFalse(win.peers)
        win.paint()
        self.assertEqual(win.screen.get_at((102, 105))[:3], (0, 0, 0))


@unittest.skipUnless(PLINK, "real plink required")
class Plink(unittest.TestCase):
    def test_duplex_through_pinned_ssh(self):
        events, received = queue.Queue(), queue.Queue()

        def respond(cmd, pipe, stderr):
            received.put(cmd)
            pipe.write(b'VTM:peers [["bbbbbbbbbbbb","bob",121,122,1]]\n')
            pipe.flush()
            received.put(pipe.readline())
            return 0

        respond.duplex = True
        opts = VideoOptions(102, 6002, "", user="tester")
        with tempfile.TemporaryDirectory() as home, FakeSSHServer() as server:
            server.run_command = respond
            data = dict(settings=str(Path(home) / "test.json"), plink=PLINK, host="127.0.0.1",
                        port=server.port, host_key=server.fingerprint)
            session = ps.PointerSession(opts, lambda s, u: app.RemoteCommand(data, s, u, duplex=True),
                                        lambda kind, val: events.put((kind, val)))
            prefix = find_screen_script(102, 6002, pointer=True)
            try:
                session.open(prefix, opts.user)
                self.assertEqual(events.get(timeout=12), ("peers", [("bbbbbbbbbbbb", "bob", 121, 122, 1)]))
                session.send(55, 66, 1)
                self.assertEqual(received.get(timeout=3), ps.command(prefix, opts.user, session.key, False))
                self.assertEqual(received.get(timeout=3), b"55 66 1\n")
                self.assertEqual(events.get(timeout=5)[0], "pointer_error")
                self.assertTrue(session.remote.stdin.closed)
                self.assertTrue(session.remote.stdout.closed)
                self.assertTrue(session.remote._proc.stderr.closed)
            finally:
                session.close()
