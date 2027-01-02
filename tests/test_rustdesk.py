"""Tests of the way through RustDesk: the real official client, a fake RustDesk computer on 127.0.0.1.

The fake SSH server "does not answer directly": the only way there is through RustDesk.
"""
import os
import shutil
import socket
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from desktop import WINDOWS, close, listening, shown
from fake_rustdesk_peer import FakeRustDeskPeer
from test_tunnel import (PLINK, VIEWER, FakeSSHServer, FakeVncServer, app, collect, free_port,
                         tearDownModule)  # noqa: F401
from test_window import video_command

BUNDLE = app.TOOLS_DIR / app.system.RUSTDESK_ARCHIVE.format(app.RUSTDESK_VERSION)
SSH_HERE = ("127.0.0.1", 40022)         # where the fake server says it has SSH


# The shape of what RustDesk's public server answers to whoever has not signed in.
LOGIN_NEEDED = ("The connection is not allowed.\n\nThis public server currently requires users to log in "
                "before connecting.\n\nPlease log in first.\n\nLogin guide:\nhttps://example.com/guide\n\n"
                "Do not use it for production.")


class SavedFile(unittest.TestCase):
    """The file where RustDesk remembers a computer."""

    WRITTEN_BY_RUSTDESK = ("password = [\n    1,\n]\nview_style = 'original'\nport_forwards = [\n"
                           "    [\n    2222,\n    'local[h]ost',\n    22,\n],\n    [\n    6001,\n"
                           "    \"10.0.0.5\",\n    6001,\n],\n]\ndirect_failures = 0\n\n"
                           "[options]\nalias = 'x'\n\n[info]\nusername = 'u'\nplatform = 'Windows'\n")

    def test_reads_what_rustdesk_writes(self):
        self.assertEqual(app.read_forwards(self.WRITTEN_BY_RUSTDESK)[0],
                         [(2222, "local[h]ost", 22), (6001, "10.0.0.5", 6001)])

    def test_changes_only_the_tunnels(self):
        text = app.write_forwards(self.WRITTEN_BY_RUSTDESK, [(1, "a", 2)])
        self.assertEqual(app.read_forwards(text)[0], [(1, "a", 2)])
        before, after = self.WRITTEN_BY_RUSTDESK.split("port_forwards"), text.split("port_forwards")
        self.assertEqual(before[0], after[0])
        self.assertTrue(after[1].endswith(before[1].split("],\n]")[1]))

    def test_new_or_incomplete_files_get_a_platform(self):
        for text in ("", "port_forwards = []\n", "[info]\nusername = 'u'\n",
                     "[options]\na = 'b'\n\n[info]\nplatform = ''\n"):
            with self.subTest(text):
                new = app.write_forwards(text, [(1, "a", 2)])
                self.assertEqual(app.read_forwards(new)[0], [(1, "a", 2)])
                self.assertEqual(new.count("[info]"), 1)
                self.assertEqual(new.count("platform = 'Linux'"), 1)
                self.assertLess(new.index("port_forwards"), new.index("["  "info]"))

    def test_reasons(self):
        def code(reason):
            try:
                app.Route._explain(f"[2026] ERROR [src\\client.rs:5015] Connection closed: {reason}(0)\n")
            except app.RouteError as exc:
                return exc.failure.code, exc.failure.retry
        self.assertEqual(code("Failed to connect: the target device is offline or does not exist."
                              ": Please try later"), ("rd_offline", True))
        self.assertEqual(code("Login required for public server"), ("rd_login", False))
        self.assertEqual(code("Timeout"), ("rd_network", True))
        # In real life the explanation comes some paragraphs after the first line.
        self.assertEqual(code(LOGIN_NEEDED), ("rd_login", False))
        self.assertEqual(code("Not today.\n\nTry tomorrow.")[0], "rd_network")
        for text in ("You are not logged in", "Please sign-in first", "LOGIN REQUIRED",
                     "Please log in. If your account does not exist yet, one is created."):
            self.assertEqual(code(text)[0], "rd_login", text)
        for text in ("Error signing the request", "Too many devices on this account", "See catalog index"):
            self.assertEqual(code(text)[0], "rd_network", text)
        for text, shown in (
                ("The connection is not allowed.\n\nOnly inside one city.\n\nBye.", "connect: Only inside one city[.]$"),
                ("Host sconosciuto. (os error 11001)", "11001[)][.] Check your Internet connection[.]$"),
                ("failed to lookup address information: Name or service not known", "Internet connection[.]$"),
                ("Failed to connect to rs-ny.example.com:21116: deadline has elapsed", "Check your Internet"),
                ("ID does not exist", "does not know the ID"),
                ("Remote desktop is offline", "not online in RustDesk")):
            with self.assertRaisesRegex(app.RouteError, shown):
                app.Route._explain(f"[2026-12-26 21:57:07] ERROR Connection closed: {text}(0)\r\n")
        said = []
        with self.assertRaisesRegex(app.RouteError, r"RustDesk cannot connect: Not today\.$"):
            app.Route._explain("[2026-12-26 21:57:07] ERROR Connection closed: Not today.\n\nTry tomorrow.(0)\n"
                               "[2026-12-26 21:57:08] INFO please log in\n", said.append)
        self.assertEqual(said, ["RustDesk says: Not today. Try tomorrow."])
        self.assertIsNone(app.Route._explain("INFO new connection from 127.0.0.1:5\n"))

    def test_reads_the_log_of_a_rustdesk_opened_by_the_user_too(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(app, "RUSTDESK_DIR", Path(home)), \
                mock.patch.object(app.system, "RUSTDESK_LOGS", "log"):
            rustdesk = app.RustDesk(app.system.ChildJob())
            self.assertEqual(rustdesk.new_log(), "")
            (Path(home) / "log" / "flutter_ffi").mkdir(parents=True)
            (Path(home) / "log" / "server").mkdir()
            theirs = Path(home) / "log" / "rustdesk_rCURRENT.log"
            ours = Path(home) / "log" / "flutter_ffi" / "rustdesk_rCURRENT.log"
            theirs.write_text("old\n")
            rustdesk.mark_log()
            with theirs.open("a") as log:
                log.write("new\n")
            ours.write_text("ours\n")
            (Path(home) / "log" / "server" / "x_rCURRENT.log").write_text("other\n")
            self.assertEqual(sorted(rustdesk.new_log().split()), ["new", "ours"])
            theirs.write_text("a\n")                    # a new file with the same name
            self.assertIn("a", rustdesk.new_log().split())

    def test_private_rustdesk_server_on_this_pc_is_bypassed(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(app, "RUSTDESK_DIR", Path(home)), \
                mock.patch.object(app.SERVER, "rustdesk_id", "123456789"):
            rustdesk = app.RustDesk(app.system.ChildJob())
            self.assertEqual(rustdesk._peer_file().name, "123456789.toml")
            config = Path(home) / app.system.RUSTDESK_CONFIG
            config.mkdir(exist_ok=True)
            (config / "RustDesk2.toml").write_text(
                "[options]\ncustom-rendezvous-server = 'rd.example.com'\n")
            self.assertEqual(rustdesk._peer_file().name, "123456789@public.toml")


@unittest.skipUnless(PLINK and VIEWER and BUNDLE.is_file(), "servono plink, TightVNC e RustDesk")
class ThroughRustDesk(unittest.TestCase):
    def setUp(self):
        collect()
        if app.system.RUSTDESK_HANDS_OVER and app.system.find_window(app.RustDesk.MAIN_WINDOW, "RustDesk"):
            self.skipTest("close RustDesk to run these tests")
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        for folder in ("AppData/Local", "Desktop", "Documents"):
            os.makedirs(os.path.join(self.home, folder))
        rustdesk = Path(self.home) / ("AppData/Roaming/RustDesk" if WINDOWS else ".config/rustdesk")
        self.config = rustdesk / app.system.RUSTDESK_CONFIG
        self.config.mkdir(parents=True)
        (self.config / "RustDesk_local.toml").write_text("[options]\nenable-check-update = 'N'\n")
        self.vnc = FakeVncServer(password=app.SERVER.password[:8]).start()
        self.addCleanup(self.vnc.stop)
        self.ports = {d: free_port() for d in app.DISPLAYS}
        self.server = FakeSSHServer(forward_map={p: self.vnc.port for p in self.ports.values()}).start()
        self.addCleanup(self.server.stop)
        self.peer = self.new_peer({SSH_HERE: ("127.0.0.1", self.server.port)})
        # This moves RustDesk's folders too: the real ones are left alone.
        home = mock.patch.dict(os.environ, {"USERPROFILE" if WINDOWS else "HOME": self.home})
        home.start()
        self.addCleanup(home.stop)
        self.patch(app, "RUSTDESK_DIR", rustdesk)
        if not WINDOWS:
            self.patch(app.system, "RUSTDESK_LOGS", Path(self.home) / ".local/share/logs/RustDesk")
        self.patch(app.TunnelManagerApp, "_refresh_viewers", mock.Mock())
        self.patch(app.TunnelManagerApp, "check_updates", mock.Mock())
        self.patch(app, "video_command", video_command)
        self.patch(app.SERVER, "rustdesk_id", f"127.0.0.1:{self.peer.port}")
        self.patch(app.SERVER, "ssh_port", free_port())            # nobody answers here
        self.patch(app, "port_for", self.ports.get)
        self.patch(app.tailnet, "status", lambda: app.tailnet.Status("Stopped"))

        self.settings = app.Settings(Path(self.home) / "settings.json")
        self.settings["host_keys"] = {app.host_id(): self.server.fingerprint}
        self.settings["user"] = "tester"
        self.settings["compression"] = {str(d): False for d in app.DISPLAYS}
        self.root = tk.Tk()
        self.errors = []
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        self.window = app.TunnelManagerApp(self.root, self.settings)
        self.rustdesk = self.window.route.rustdesk
        self.addCleanup(self.close)

    def new_peer(self, targets, **kw):
        peer = FakeRustDeskPeer(app.SERVER.rustdesk_password, targets=targets, **kw).start()
        self.addCleanup(peer.stop)
        return peer

    def patch(self, target, name, value):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def close(self):
        proc = self.rustdesk.proc
        if not self.window.closing:
            with mock.patch.object(app.messagebox, "askokcancel", return_value=True):
                self.window.quit()
        self.assertEqual(self.errors, [])
        self.assertTrue(proc is None or proc.poll() is not None, "RustDesk was left running")

    def until(self, condition, timeout=25):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.root.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail(f"it did not happen: {self.window.status}\n" + "\n".join(self.window.log_lines)
                  + f"\n{self.peer.events}")

    def state(self, disp=102):
        return self.window.status[disp].state

    def visible_windows(self):
        return [title for _, _, title in shown(self.login().pid)]

    def login(self):
        """The RustDesk with the window to sign in. On Linux it is not the one with the tunnels."""
        return self.rustdesk.signing or self.rustdesk.proc

    def forwards(self):
        return app.read_forwards(self.rustdesk._peer_file().read_text(encoding="utf-8"))[0]

    def test_one_click_opens_the_screen_without_showing_rustdesk(self):
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready")
        self.assertEqual(self.server.count("auth-ok"), 1)
        first = self.rustdesk.proc
        self.window.open_tunnel(103)                    # the second display uses the same RustDesk
        self.until(lambda: self.state(103) == app.OPEN)
        self.assertIs(self.rustdesk.proc, first)
        self.until(lambda: not self.visible_windows())
        self.assertIn("through RustDesk", self.window.address.cget("text"))
        self.assertTrue(self.window.rustdesk_button.winfo_ismapped())
        # No ports open to the network: RustDesk listens only on 127.0.0.1.
        addresses = listening(first.pid)
        self.assertTrue(addresses)
        self.assertTrue(all(a.startswith("127.0.0.1:") for a in addresses), addresses)

        self.window.stop_all()                          # without tunnels RustDesk is no longer needed
        self.until(lambda: first.poll() is not None)
        self.until(lambda: not self.window.rustdesk_button.winfo_ismapped())

    def test_display_103_missing_wolf_uses_hevc_through_rustdesk(self):
        # Real RustDesk, plink, viewer and HEVC decoder, local test peers.
        # No shell command from the test server is executed.
        from test_video import hevc_stream
        video = hevc_stream((480, 270))

        def respond(command, pipe, stderr):
            if "VTM:missing" in command:
                pipe.write(b"VTM:missing\n")
                pipe.flush()
                return 0
            if "ffmpeg" in command and "x11grab" in command:
                return video(command, pipe, stderr)
            return 1

        self.server.run_command = respond
        self.window.set_mode("auto", 103)
        self.window.open_screen(103)

        def playing():
            screen = self.window._screen(103)
            return screen and any("VNC · SSH" in t and "fps" in t for _, _, t in shown(screen.proc.pid))

        self.until(playing, timeout=55)
        self.assertTrue(self.rustdesk.running())
        self.assertEqual(self.window.media_label(103), "VNC · SSH")
        commands = [c for _, name, c in self.server.events if name == "exec"]
        self.assertTrue(any("VTM:missing" in c for c in commands))
        self.assertFalse(any("VTM-UDP" in c for c in commands))
        self.assertEqual(self.window.video_mode(103), "auto")

    @unittest.skipUnless(os.environ.get("VTM_TEST_RUSTDESK_WOLF") == "1",
                         "requires a disposable Wolf relay and X11 :3")
    def test_display_103_wolf_hevc_through_rustdesk(self):
        # The local SSH fixture accepts only two fixed test helpers. Compare
        # the uploaded code with our checkout and run local files exclusively.
        import re
        import subprocess
        import sys
        import video_window
        import wolf_control
        from desktop import question

        spec = video_window.VideoOptions(103, 6003, "", user="tester", backend="wolf", rustdesk=True)
        helper = Path(__file__).resolve().parents[1] / "wolf_x11.py"

        def respond(command, pipe, stderr):
            if command == "exec python3 -I -u /etc/vtm-wolf/relay.py 103 8":
                args = ["/usr/bin/python3", "-I", "-u", "/etc/vtm-wolf/relay.py", "103", "8"]
            else:
                identifier = re.search(r" VTM-([0-9a-f]{12})-tester 0$", command)
                if not identifier:
                    return 1
                expected, payload = wolf_control.bootstrap(spec, identifier[1])
                if command != expected:
                    return 1
                pipe.write(b"VTM:load\n")
                pipe.flush()
                remaining = memoryview(payload)
                while remaining:
                    part = pipe.read(len(remaining))
                    if not part or part != remaining[:len(part)]:
                        return 1
                    remaining = remaining[len(part):]
                args = [sys.executable, "-B", "-u", str(helper), "103", "shared", "VTM-123456abcdef-tester", "0"]
            try:
                return subprocess.run(args, stdin=pipe, stdout=pipe, timeout=60).returncode
            except subprocess.TimeoutExpired:
                return 1

        respond.duplex = respond.unbuffered = True
        self.server.run_command = respond
        self.window.set_mode("wolf", 103)
        self.window.open_screen(103)

        def playing():
            screen = self.window._screen(103)
            if not screen:
                return False
            self.assertFalse(question(screen.proc.pid), "Unexpected fallback while streaming Wolf")
            return any("Wolf · RustDesk" in title and "fps" in title
                       for _, _, title in shown(screen.proc.pid))

        self.until(playing, timeout=50)
        self.assertTrue(self.rustdesk.running())
        self.assertEqual(self.window.media_label(103), "Wolf · RustDesk")
        self.assertFalse(self.vnc.clients)
        self.assertEqual(self.server.count("exec"), 2)
        print("Verified display 103 through the official RustDesk client, plink, Wolf and Moonlight")

    def test_direct_connection_does_not_start_rustdesk(self):
        self.window.route.use_rustdesk = False
        app.SERVER.ssh_port = self.server.port
        self.settings["host_keys"] = {app.host_id(): self.server.fingerprint}
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN)
        self.assertIsNone(self.rustdesk.proc)
        self.assertEqual(self.peer.events, [])

    def test_finds_ssh_on_port_22(self):
        self.peer.targets = {("127.0.0.1", 22): ("127.0.0.1", self.server.port)}
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN)
        self.assertEqual(self.window.route._best, 1)

    def test_ssh_off_on_the_server(self):
        self.peer.targets = {}
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.FAILED)
        self.assertEqual(self.window.status[102].code, "rd_refused")
        self.assertIsNone(self.rustdesk.proc)

    def test_wrong_password_shows_rustdesk_and_tries_once(self):
        self.peer.password = "another one"
        self.patch(app.Route, "SHOW_AFTER", 2)
        self.patch(app.Route, "LOGIN_TIMEOUT", 5)
        self.window.open_tunnel(102)
        self.until(lambda: "waiting" in self.window.status[102].detail)
        self.assertTrue(self.visible_windows())
        self.until(lambda: self.state() == app.FAILED)
        self.assertEqual(self.window.status[102].code, "rd_waiting")
        self.assertEqual(self.peer.count("login"), 1)   # too many attempts would lock us out

    def test_tries_again_when_the_first_connection_is_lost(self):
        self.settings["auto_reconnect"] = True
        self.patch(app, "RETRY_DELAYS", (0.3,))
        real, lost = app.Route.address, []

        def address(route, *args):
            found = real(route, *args)
            if not lost:
                lost.append(1)
                return "127.0.0.1", self.closing.getsockname()[1]
            return found
        self.closing = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.closing.close)
        threading.Thread(target=lambda: self.closing.accept()[0].close(), daemon=True).start()
        self.patch(app.Route, "address", address)
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN)
        self.assertEqual(lost, [1])

    def test_comes_back_after_a_drop(self):
        self.settings["auto_reconnect"] = True
        self.patch(app, "RETRY_DELAYS", (0.3,))
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready")
        self.peer.drop_all()
        self.until(lambda: self.state() == app.WAITING)
        self.until(lambda: self.state() == app.OPEN and self.window._screen(102))

    def test_user_tunnels_are_set_aside_and_put_back(self):
        mine = [(2222, "10.0.0.7", 22), (self.ports[102], "localhost", 6002)]
        path = self.rustdesk._peer_file()
        path.parent.mkdir(parents=True)
        path.write_text(app.write_forwards("", mine), encoding="utf-8")
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN)
        self.assertIn(mine[0], self.forwards())
        self.assertNotIn(mine[1], self.forwards())
        self.window.close_tunnel(102)
        self.until(lambda: self.rustdesk.proc is None)
        self.assertEqual(set(mine), {f for f in self.forwards() if f[0] not in app.RustDesk.PORTS})

    def test_login_request_opens_rustdesk_and_resumes(self):
        real, refused = app.Route._through, []

        def through(route, *args):
            if not refused:
                refused.append(1)
                route.rustdesk.stop()
                raise app.RouteError("rd_login", "sign in")
            return real(route, *args)
        self.patch(app.Route, "_through", through)
        self.patch(app.messagebox, "askokcancel", lambda *a, **k: True)
        self.window.open_tunnel(102)
        title = f"RustDesk ({app.APP_NAME})" if WINDOWS else "RustDesk"
        self.until(lambda: self.window.route.signing_in and self.login() and title in self.visible_windows())
        self.until(lambda: not any("Port Forward" in t for t in self.visible_windows()))
        local = self.config / "RustDesk_local.toml"

        def signed_in():
            # RustDesk writes the file again when its window moves: keep trying.
            try:
                text = local.read_text(encoding="utf-8")
            except PermissionError:         # RustDesk is writing it right now
                return False
            if self.window.route.signing_in and "access_token" not in text:
                local.write_text(text.replace("[options]", "[options]\naccess_token = 'fake'"),
                                 encoding="utf-8")
            return self.state() == app.OPEN
        self.until(signed_in)
        self.assertEqual(self.window.login_waiting, [])

    def refuse_login_until(self, allowed):
        """RustDesk's public server asks for a sign-in: the fake peer cannot, so it is played here."""
        real = app.Route._through

        def through(route, *args):
            if allowed():
                return real(route, *args)
            route.rustdesk.stop()
            raise app.RouteError("rd_login", "sign in")
        self.patch(app.Route, "_through", through)
        self.patch(app.messagebox, "askokcancel", mock.Mock(return_value=True))

    def test_answer_of_the_public_server_leads_to_the_login_button(self):
        answer, log = app.ssh_answer, (f"[2026-12-26 21:57:07.6 +01:00] ERROR [src\\client.rs:5015] Connection "
                                       f"closed: {LOGIN_NEEDED}(0)\n[2026-12-26 21:57:07.7 +01:00] DEBUG end\n")
        ours = app.RustDesk.PORTS
        self.patch(app, "ssh_answer", lambda h, p, *a: "closed" if p in ours else answer(h, p, *a))
        self.patch(app.RustDesk, "new_log", lambda _self: log)
        self.patch(app.messagebox, "askokcancel", mock.Mock(return_value=True))
        local = self.config / "RustDesk_local.toml"
        local.write_text("[options]\nenable-check-update = 'N'\n\n[ui_flutter]\npeer-tab-index = '1'\nother = 'x'\n")
        self.window.open_tunnel(102)
        self.until(lambda: self.window.route.signing_in and self.rustdesk.visible(app.RustDesk.MAIN_WINDOW))
        self.assertIn("peer-tab-index = '3'", local.read_text(encoding="utf-8"))
        self.assertIn("Login button", app.messagebox.askokcancel.call_args.args[1])
        self.assertEqual(self.peer.count("login"), 0)       # no attempts while the user signs in
        self.login().kill()
        self.until(lambda: not self.window.login_open)
        text = local.read_text(encoding="utf-8")
        self.assertIn("peer-tab-index = '1'", text)
        self.assertIn("other = 'x'", text)

    def refuse_like_the_public_server(self):
        answer, ours = app.ssh_answer, app.RustDesk.PORTS
        self.patch(app, "ssh_answer", lambda h, p, *a: "closed" if p in ours else answer(h, p, *a))
        self.patch(app.RustDesk, "new_log", lambda _self: f"[2026-1 ERROR Connection closed: {LOGIN_NEEDED}(0)\n")
        self.patch(app.messagebox, "askokcancel", mock.Mock(return_value=True))

    def test_still_refused_after_signing_in(self):
        self.refuse_like_the_public_server()
        self.patch(app.RustDesk, "token", lambda _self: "new" if self.window.route.signing_in or
                   self.window.route._signed_in else "")
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.FAILED and self.window.status[102].code == "rd_refused")
        self.assertIn("still refuses", self.window.status[102].detail)
        self.assertEqual(app.messagebox.askokcancel.call_count, 1)
        self.until(lambda: self.rustdesk.proc is None)

    @unittest.skipUnless(app.system.RUSTDESK_HANDS_OVER, "only on Windows theirs does the work of ours")
    def test_the_users_own_rustdesk_is_not_signed_in(self):
        self.refuse_like_the_public_server()
        self.patch(app.RustDesk, "ours", lambda _self: False)
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.FAILED)
        self.assertIn("The RustDesk you have open is not signed in", self.window.status[102].detail)
        app.messagebox.askokcancel.assert_not_called()

    def test_open_all_goes_on_after_the_sign_in(self):
        done = []
        self.refuse_login_until(lambda: done)
        self.window.start_all()
        self.until(lambda: self.window.route.signing_in)
        done.append(1)
        self.patch(app.RustDesk, "token", lambda _self: "new")
        self.until(lambda: all(self.state(d) == app.OPEN for d in app.DISPLAYS), timeout=40)
        self.assertEqual(app.messagebox.askokcancel.call_count, 1)

    def test_display_cancelled_during_the_sign_in_stays_closed(self):
        done = []
        self.refuse_login_until(lambda: done)
        self.window.open_tunnel(102)
        self.until(lambda: self.window.route.signing_in)
        self.window.close_tunnel(102)
        done.append(1)
        self.patch(app.RustDesk, "token", lambda _self: "new")
        self.until(lambda: not self.window.login_open)
        self.assertEqual(self.state(102), app.CLOSED)

    def test_start_page_is_left_alone_if_the_file_cannot_be_read(self):
        local = self.config / "RustDesk_local.toml"
        with mock.patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertIsNone(self.rustdesk.open_on("3"))
        self.assertIn("enable-check-update", local.read_text())

    def test_start_page_is_changed_and_put_back(self):
        local = self.config / "RustDesk_local.toml"
        for before in ("", "[options]\na = 'b'\n", "x = 1\n\n[ui_flutter]\nb = 'c'\n",
                       "[ui_flutter]\npeer-tab-index = '2'\nb = 'c'\n"):
            with self.subTest(before):
                local.write_text(before)
                page = self.rustdesk.open_on("3")
                text = local.read_text()
                self.assertEqual((text.count("[ui_flutter]\npeer-tab-index = '3'\n"), text.count("peer-tab")), (1, 1))
                self.assertEqual(self.rustdesk.open_on(page), "3")
                self.assertEqual(local.read_text().replace("\n[ui_flutter]\n", "") if "ui_" not in before
                                 else local.read_text(), before)

    def test_other_displays_wait_while_the_user_signs_in(self):
        done = []
        self.refuse_login_until(lambda: done)
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.window.route.signing_in and self.rustdesk.visible(app.RustDesk.MAIN_WINDOW))
        signing_in = self.login()
        self.window.open_tunnel(103)
        self.until(lambda: "signing in" in self.window.status[103].detail)
        self.assertEqual(self.window.rustdesk_button.cget("text"), "Show RustDesk")
        self.window._rescan()
        self.assertIs(self.login(), signing_in)
        self.assertIsNone(signing_in.poll())
        done.append(1)
        self.patch(app.RustDesk, "token", lambda _self: "new")
        self.until(lambda: self.state(102) == self.state(103) == app.OPEN)
        self.assertEqual(app.messagebox.askokcancel.call_count, 1)
        self.until(lambda: self.window._screen(102))

    def test_closing_the_login_window_ends_the_sign_in(self):
        self.refuse_login_until(lambda: False)
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.window.route.signing_in and self.rustdesk.visible(app.RustDesk.MAIN_WINDOW))
        time.sleep(1)                                   # RustDesk is still arranging its windows
        for hwnd in self.rustdesk._windows(app.RustDesk.MAIN_WINDOW):
            close(hwnd)
        self.until(lambda: not self.window.login_open, timeout=8)
        self.assertEqual((self.state(), self.window.open_next), (app.FAILED, {}))
        self.assertIn("closed before the sign-in was finished", self.window.status[102].detail)
        self.assertIsNone(self.rustdesk.proc)

    def test_cancelling_one_display_leaves_the_others_open(self):
        self.window.open_tunnel(102)
        self.until(lambda: self.state(102) == app.OPEN)
        first, answer = self.rustdesk.proc, app.ssh_answer
        self.patch(app, "ssh_answer", lambda h, p, s, keep: answer(h, self.mute.getsockname()[1], s, keep))
        self.mute = socket.create_server(("127.0.0.1", 0))      # connects but never says anything
        self.addCleanup(self.mute.close)
        self.window.open_tunnel(103)
        self.until(lambda: "through RustDesk" in self.window.status[103].detail)
        self.window.close_tunnel(103)
        self.until(lambda: not self.window.sessions[103].alive())
        self.assertIs(self.rustdesk.proc, first)
        self.assertEqual((first.poll(), self.state(102)), (None, app.OPEN))

    def test_error_on_one_display_leaves_the_others_open(self):
        self.window.open_tunnel(102)
        self.until(lambda: self.state(102) == app.OPEN)
        first = self.rustdesk.proc
        with mock.patch.object(app, "ssh_answer", return_value="closed"):
            self.window.open_tunnel(103)
            self.until(lambda: self.state(103) == app.FAILED)
        self.assertEqual(self.window.status[103].code, "rd_refused")
        self.assertEqual((first.poll(), self.state(102)), (None, app.OPEN))
        self.window.open_tunnel(103)
        self.until(lambda: self.state(103) == app.OPEN)

    def test_button_shows_and_hides_the_rustdesk_window(self):
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN and not self.visible_windows())
        button = self.window.rustdesk_button
        button.invoke()
        self.until(self.visible_windows)
        self.assertEqual(button.cget("text"), "Hide RustDesk")
        button.invoke()
        self.until(lambda: not self.visible_windows())
        self.assertEqual((button.cget("text"), self.state()), ("Show RustDesk", app.OPEN))

    def test_question_about_the_fingerprint_keeps_rustdesk_running(self):
        self.settings["host_keys"] = {}
        kept = []

        def ask(*_a, **_k):
            for _ in range(3):
                self.window._rescan()
            kept.append(self.rustdesk.proc)
            return True
        self.patch(app.messagebox, "askyesno", ask)
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN)
        self.assertIsNotNone(kept[0])
        self.assertIs(self.rustdesk.proc, kept[0])

    def test_reconnects_when_ssh_comes_back_later_than_rustdesk(self):
        self.settings["auto_reconnect"] = True
        self.patch(app, "RETRY_DELAYS", (0.3,))
        self.window.open_tunnel(102)
        self.until(lambda: self.state() == app.OPEN)
        targets, self.peer.targets = self.peer.targets, {}
        self.server.drop_all("fin")
        self.until(lambda: self.window.status[102].detail.startswith("RustDesk cannot reach"))
        self.assertEqual(self.state(), app.WAITING)
        self.peer.targets = targets
        self.until(lambda: self.state() == app.OPEN)

    def test_tunnel_opened_by_hand_in_rustdesk_is_used(self):
        relay = FakeSSHServer(forward_map=self.server.forward_map).start()
        self.addCleanup(relay.stop)
        self.patch(app, "RUSTDESK_MANUAL_PORT", relay.port)
        self.window.open_tunnel(102)                    # held by Python: not RustDesk's tunnel
        self.until(lambda: self.state() == app.OPEN)
        self.assertEqual(relay.count("connected"), 0)
        self.window.close_tunnel(102)
        self.until(lambda: self.rustdesk.proc is None)
        self.patch(app.system, "process_path", lambda pid: os.path.join("x", app.RUSTDESK.exe))
        self.window.open_tunnel(103)
        self.until(lambda: self.state(103) == app.OPEN)
        self.assertEqual(self.window.sessions[103].endpoint, ("127.0.0.1", relay.port))
        self.assertIsNone(self.rustdesk.proc)

    def test_tunnels_set_aside_survive_a_crash(self):
        mine = (self.ports[102], "localhost", 6002)
        path = self.rustdesk._peer_file()
        path.parent.mkdir(parents=True)
        path.write_text(app.write_forwards("", [mine]), encoding="utf-8")
        self.rustdesk._prepare()
        self.assertNotIn(mine, self.forwards())
        app.RustDesk(app.system.ChildJob())                    # the program starts again
        self.assertIn(mine, self.forwards())
        self.assertFalse(self.rustdesk._aside_file().exists())

    def test_tunnels_left_in_the_users_rustdesk_are_found_again(self):
        self.rustdesk._prepare()
        ports, again = self.rustdesk.ports, app.RustDesk(app.system.ChildJob())
        with mock.patch.object(app.system, "listening_ports", lambda ports=None: dict.fromkeys(ports, 7)):
            with mock.patch.object(app.system, "process_path", lambda pid: os.path.join("x", "other.exe")):
                self.assertFalse(again._adopt())
            with mock.patch.object(app.system, "process_path", lambda pid: os.path.join("x", app.RUSTDESK.exe.upper())):
                self.assertTrue(again._adopt())
        self.assertEqual(again.ports, ports)

    def test_damaged_program_folder_is_unpacked_again(self):
        self.patch(app, "DATA_DIR", Path(self.home) / "data")
        (app.DATA_DIR / "rustdesk-cut-short").mkdir(parents=True)
        program = Path(app.rustdesk_program())
        lost = program.parent / ("librustdesk.dll" if WINDOWS else "rustdesk")
        lost.unlink()
        self.assertEqual(Path(app.rustdesk_program()), program)
        self.assertTrue(lost.is_file())
        self.assertEqual([p.name for p in app.DATA_DIR.iterdir()], [program.parent.name])

    def test_cancelled_login_leaves_nothing_running(self):
        self.patch(app.Route, "_through", mock.Mock(side_effect=app.RouteError("rd_login", "sign in")))
        self.patch(app.messagebox, "askokcancel", lambda *a, **k: False)
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.state() == app.FAILED and not self.window.login_waiting)
        self.until(lambda: self.rustdesk.proc is None)
        self.assertEqual(self.window.open_next, {})


if __name__ == "__main__":
    unittest.main()
