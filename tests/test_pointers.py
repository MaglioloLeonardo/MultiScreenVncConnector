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

import mpx_server as mpx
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

    def test_drag_shortcut_and_text_order_under_heavy_motion(self):
        session = ps.PointerSession(VideoOptions(102, 6002, ""), None, mock.Mock())
        session.ready = True
        session.send_key(True, 0xffe3)
        session.send(41, 52, 1)
        for pos in range(6000):
            session.send(pos, 53, 1)
        session.send(88, 52, 0)
        session.send_key(False, 0xffe3)
        session.send_text(232)
        self.assertEqual([line for _, line in session.outgoing],
                         [b"k 1 65507\n", b"41 52 1\n", b"5999 53 1\n", b"88 52 0\n", b"k 0 65507\n", b"t 232\n"])
        session.close()
        self.assertFalse(session.outgoing)

    def test_server_keyboard_uses_shift_altgr_and_cleans_up_held_keys(self):
        kb = mpx.Keyboard.__new__(mpx.Keyboard)
        kb.display, kb.id, kb.held = 1, 21, {}
        kb.maps = {(0, 0): {65: (38, True, False), 97: (38, False, False), 64: (47, False, True)}}
        kb.maps[0, 2] = {201: (34, True, False)}
        kb.lock_mods = mock.Mock(return_value=1)
        kb.code = lambda d, sym: {kb.SHIFT: 50, kb.LEVEL3: 108, 0xffe3: 37}.get(sym, 0)
        sent = []
        kb.inject = lambda d, code, down, t: sent.append((code, down))
        self.assertTrue(kb.text(65, 0, 0))
        self.assertTrue(kb.text(64, 0, 0))
        self.assertFalse(kb.text(233, 0, 0))
        self.assertEqual(sent, [(50, 1), (38, 1), (38, 0), (50, 0),
                                (108, 1), (47, 1), (47, 0), (108, 0)])
        sent.clear()
        kb.key(1, kb.SHIFT)
        kb.key(1, kb.SHIFT)
        kb.text(97, 0, 0)
        kb.key(1, 0xffe3)
        kb.release()
        self.assertEqual(sent, [(50, 1), (50, 0), (38, 1), (38, 0), (50, 1),
                                (37, 1), (37, 0), (50, 0)])
        self.assertFalse(kb.held)
        kb.lock_mods.assert_not_called()
        self.assertTrue(kb.text(201, 0, 0))
        self.assertEqual(kb.lock_mods.call_args_list, [mock.call(1, 21, 2, 2), mock.call(1, 21, 2, 0)])
        self.assertEqual(sent[-4:], [(50, 1), (34, 1), (34, 0), (50, 0)])

    def test_keyboard_focus_targets_the_client_inside_the_frame(self):
        kb = mpx.Keyboard.__new__(mpx.Keyboard)
        kb.display, kb.root, kb.id, kb.wm_state = 1, 23, 18, 1234
        windows = {23: 31, 31: 47, 47: 52}

        def translate(d, root, current, x, y, dx, dy, child):
            child._obj.value = windows.get(current, 0)
            return True

        def properties(d, current, count):
            count._obj.value = 1
            return [1234] if current == 47 else [67]

        kb.translate, kb.properties, kb.free = translate, properties, mock.Mock()
        kb.get_focus, kb.set_focus = mock.Mock(), mock.Mock()
        kb.focus(201, 111)
        kb.get_focus.assert_called_once()
        kb.set_focus.assert_called_once_with(1, 18, 47, 0)
        self.assertEqual(kb.free.call_count, 2)

    def test_focus_changes_on_click_only_and_does_not_follow_scroll_or_drag(self):
        server = mpx.Pointers.__new__(mpx.Pointers)
        server.id, server.display, server.mask, server.last_pos = 10, 1, 0, None
        server.cancelled, server.core, server.root = False, 0, 23
        server.keyboard, server.move, server.button, server.check_selected = [mock.Mock() for _ in range(4)]
        server.position = mock.Mock(return_value=(0, 0))
        for line in (b"10 10 0", b"10 10 1", b"19 21 1", b"19 21 0", b"22 23 8", b"22 23 0", b"41 45 0",
                     b"k 1 65507", b"k 0 65507", b"t 97"):
            server.input(line)
        server.keyboard.focus.assert_called_once_with(10, 10)
        self.assertEqual(server.keyboard.key.call_args_list, [mock.call(1, 65507), mock.call(0, 65507)])
        server.keyboard.text.assert_called_once_with(97, 0, 0)
        self.assertEqual(server.move.call_count, 5)  # refresh even at the previous coordinates
        server.id = 0
        for line in (b"10 10 0", b"k 1 65507", b"t 97"):
            with self.assertRaises(ValueError):
                server.input(line)

    def test_slow_peer_reader_does_not_block_or_corrupt_messages(self):
        reports = mpx.Reports()
        data = bytearray()

        def slow(fd, packet):
            if not data:
                data.extend(packet[:8])
                return 8
            data.extend(packet)
            return len(packet)

        one, two = [[self.key, "alice", 1, 2, 0]], [[self.key, "alice", 3, 4, 1]]
        with mock.patch.object(mpx.os, "write", side_effect=BlockingIOError):
            self.assertTrue(reports.flush(one))
            self.assertFalse(reports.flush(two))
        reports.unmapped = True
        with mock.patch.object(mpx.os, "write", side_effect=slow):
            self.assertFalse(reports.flush(two))
            self.assertFalse(reports.flush(two))
            self.assertTrue(reports.flush(two))
        self.assertEqual(data.decode().splitlines(), [
            "VTM:peers " + json.dumps(one), "VTM:unmapped", "VTM:peers " + json.dumps(two)])

    def test_tap_burst_preserves_both_edges_after_motion_and_focus(self):
        session = ps.PointerSession(VideoOptions(102, 6002, ""), None, mock.Mock())
        session.ready = True
        for i in range(100):
            session.send(i, 20, 1)
            session.send(i, 20, 0)
        data = b"".join(line for _, line in session.outgoing)
        self.assertEqual(data, "".join(f"{i} 20 1\n{i} 20 0\n" for i in range(100)).encode())
        session.close()

    def test_competing_click_waits_only_on_same_window_and_checks_target(self):
        server = mpx.Pointers.__new__(mpx.Pointers)
        server.id, server.display, server.core, server.mask = 10, 1, 2, 0
        server.error = server.cancelled = False
        server.keyboard, server.transition, server.enter = mock.Mock(), mock.Mock(), mock.Mock()
        server.grab, server.ungrab, server.sync = mock.Mock(), mock.Mock(), mock.Mock()
        server.check_selected = mock.Mock()
        server.masters = mock.Mock(return_value={b"Virtual core pointer": (2, 3)})
        server.widget = mock.Mock(return_value=(13, 14, 5, 6))
        server.position = mock.Mock(return_value=(80, 90, 1, 888))
        with mock.patch.object(mpx.select, "select") as poll, mock.patch.object(mpx.time, "sleep") as pause:
            server.input(b"100 100 1", last=True)
            server.transition.assert_called_once()
            server.grab.assert_not_called()
            poll.assert_not_called()
            pause.assert_not_called()
            server.transition.reset_mock()
            server.position.return_value = (80, 90, 0, 13)
            server.widget.side_effect = [(13, 14, 5, 6), (50, 51, 5, 6)]
            server.input(b"100 100 1", last=True)
            poll.assert_called_once()
            self.assertTrue(server.cancelled)
            server.input(b"115 120 1")
            server.input(b"115 120 0")
            self.assertFalse(server.cancelled)
            server.transition.assert_not_called()
            server.enter.assert_not_called()

    def test_vanishing_widget_or_departing_peer_does_not_disable_input(self):
        server = mpx.Pointers.__new__(mpx.Pointers)
        server.error = False
        server.xi_opcode = mpx.Int(131)
        for code, request, minor in [(3, 25, 0), (3, 40, 0), (129, 131, 40)]:
            err = mpx.XError(code=code, request=request, minor=minor)
            server.on_error(1, mpx.c.pointer(err))
            self.assertFalse(server.error)
        server.on_error(1, mpx.c.pointer(mpx.XError(code=3, request=131, minor=49)))
        self.assertTrue(server.error)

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

    def test_keys_text_and_cleanup_use_only_the_active_channel(self):
        win = self.window()
        pg = win.pg
        pg.display.init()
        self.addCleanup(pg.quit)
        win.on_input(pg.event.Event(pg.KEYDOWN, key=pg.K_LCTRL, scancode=224, mod=pg.KMOD_CTRL))
        win.on_input(pg.event.Event(pg.KEYDOWN, key=pg.K_c, scancode=6, mod=pg.KMOD_CTRL))
        win.on_input(pg.event.Event(pg.KEYUP, key=pg.K_c, scancode=6))
        win.on_input(pg.event.Event(pg.WINDOWFOCUSLOST))
        self.assertFalse(win.down)
        self.assertEqual(win.pointer_session.send_key.call_args_list,
                         [mock.call(True, 0xffe3), mock.call(True, 99),
                          mock.call(False, 99), mock.call(False, 0xffe3)])
        with mock.patch.object(pg.key, "get_mods", return_value=0):
            win.on_input(pg.event.Event(pg.TEXTINPUT, text="è@"))
            self.assertEqual(win.pointer_session.send_text.call_args_list, [mock.call(232), mock.call(64)])
            win.pointer_session.ready = False
            win.on_input(pg.event.Event(pg.TEXTINPUT, text="x"))
            win.on_input(pg.event.Event(pg.KEYDOWN, key=pg.K_LSHIFT, scancode=225, mod=pg.KMOD_SHIFT))
            self.assertFalse(win.down)
            self.assertEqual(win.pointer_session.send_text.call_count, 2)
            shared = self.window(False)
            shared.on_text("a")
            self.assertEqual(shared.rfb.key.call_args_list, [mock.call(True, 97), mock.call(False, 97)])
            observer = self.window(view_only=True)
            observer.on_input(pg.event.Event(pg.TEXTINPUT, text="a"))
            observer.pointer_session.send_text.assert_not_called()
        win.rfb.key.assert_not_called()

    def test_ignore_click_on_letterbox_but_release_drag_outside(self):
        win = self.window()
        pg = win.pg
        for event in (pg.MOUSEBUTTONDOWN, pg.MOUSEBUTTONUP):
            win.on_input(pg.event.Event(event, button=1, pos=(5, 5)))
        win.pointer_session.send.assert_not_called()
        win.on_input(pg.event.Event(pg.MOUSEBUTTONDOWN, button=1, pos=(35, 40)))
        win.on_input(pg.event.Event(pg.MOUSEBUTTONUP, button=1, pos=(0, 0)))
        self.assertEqual(win.pointer_session.send.call_args_list, [mock.call(50, 40, 1), mock.call(0, 0, 0)])

    def test_tag_cache_and_labels_for_duplicate_logins(self):
        win = self.window()
        pg = win.pg
        pg.font.init()
        self.addCleanup(pg.font.quit)
        win.screen = pg.Surface((420, 340))
        win.label_font = pg.font.Font(None, 18)
        first, second = "aaaaaaa11111", "bbbbbbb22222"
        win.peers = [(first, "marta", 100, 145, 0), (second, "marta", 100, 160, 1)]
        win.draw_pointers()
        overlay = win.overlay
        self.assertEqual(overlay.tags[first][0][2], " · 1")
        self.assertEqual(overlay.tags[second][0][2], " · 2")
        self.assertNotEqual(overlay.identities[first][1], overlay.identities[second][1])
        tag = overlay.tags[second][1]
        color = overlay.identities[second][1]
        win.draw_pointers()
        self.assertIs(overlay.tags[second][1], tag)
        win.peers.pop(0)
        win.draw_pointers()
        self.assertEqual(overlay.identities[second][1], color)
        self.assertEqual(overlay.tags[second][0][2], "")
        self.assertNotIn(first, overlay.tags)
        area = pg.Rect(0, 0, 400, 300)
        occupied = [pg.Rect(370, 270, 25, 30)]
        tag = overlay.place(area, occupied, (88, 27), 390, 285)
        self.assertTrue(area.contains(tag))
        self.assertFalse(tag.colliderect(occupied[0]))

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
