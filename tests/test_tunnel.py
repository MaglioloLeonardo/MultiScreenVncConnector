"""Tests of the tunnels: the real plink, fake SSH and VNC servers on 127.0.0.1.

    python -m unittest discover -s tests -v

They never contact the real server or use the real password.
"""
import gc
import importlib.machinery
import importlib.util
import queue
import os
import socket
import subprocess
import sys
import stat
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from desktop import WINDOWS, forget_putty_session       # noqa: E402
from fake_ssh_server import FakeSSHServer       # noqa: E402
from fake_vnc_server import FakeVncServer       # noqa: E402


def load_app():
    loader = importlib.machinery.SourceFileLoader("vtm", str(HERE.parent / "vnc_tunnel_manager.pyw"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("vtm", loader))
    sys.modules["vtm"] = module
    sys.dont_write_bytecode = True
    loader.exec_module(module)
    return module


app = load_app()
# Tk's objects may only be freed by the main thread. Python frees them in whatever thread happens
# to be running, which would freeze a fake server for seconds: so `collect` does it between tests.
gc.disable()
ORIGINAL = {name: getattr(app, name) for name in ("TVNVIEWER", "DISPLAYS")}
NO_SETTINGS = app.Settings(Path(tempfile.gettempdir()) / "vtm-none.json")
PLINK = app.find_tool(app.PLINK, NO_SETTINGS)
# Without TightVNC the displays are shown by the program itself, which needs PyAV and pygame-ce.
VIEWER = app.find_tool(app.VIEWER, NO_SETTINGS) if app.TIGHTVNC else not app.video_libraries_missing()

# Made-up data, and no look at the file next to the program: no test can call the real server.
app.CONNECTION_FILE = Path(tempfile.gettempdir()) / "vtm-none.json"
# Without an ID the way through RustDesk is off. The password has signs that travel badly in an address.
app.SERVER.take(app.Server("127.0.0.1", 22, ("tester", "dalton"), "not-a-secret", "", "r?d!-$@*?(=~)12"))
ORIGINAL_TARGETS = app.Server.targets
app.Server.targets = lambda self: (("127.0.0.1", 40022), ("127.0.0.1", 22))
if not WINDOWS:
    app.system._keyring_failed = True           # leaves alone the keyring of the desktop
app.PUTTY_SESSION = "VncTunnelManagerTest"      # leaves alone the session the program uses


def tearDownModule():
    forget_putty_session(app.PUTTY_SESSION)


def collect() -> None:
    gc.collect()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tunnel:
    """A Session connected to a fake server of its own, with its events collected."""

    def __init__(self, server, key=None, reconnect=True, port=None, previous=None):
        self.events = queue.Queue()
        self.log = []
        app.SERVER.ssh_port = server.port
        self.job = app.system.ChildJob()
        self.session = app.Session(
            102, PLINK, host_key=lambda: server.fingerprint if key is None else key,
            auto_reconnect=lambda: reconnect, post=lambda _s, kind, value: self.events.put((kind, value)),
            job=self.job, previous=previous)
        self.session.port = port or free_port()
        server.forward_map.setdefault(self.session.port, free_port())
        self.port = self.session.port
        self.session.start()

    def wait(self, *states, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                kind, value = self.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "log":
                self.log.append(value)
            elif value.state in states:
                return value
        raise AssertionError(f"never got to {states}; log: {self.log}")

    def stop(self):
        self.session.stop()
        self.session.join(5)
        if not self.session.alive():
            self.job.close()


@unittest.skipUnless(PLINK, "plink is not installed")
class RealPlink(unittest.TestCase):
    def setUp(self):
        self.server = FakeSSHServer().start()
        self.addCleanup(self.server.stop)

    def tunnel(self, **kw):
        t = Tunnel(self.server, **kw)
        self.addCleanup(t.stop)
        return t

    def test_opens_and_frees_the_port(self):
        t = self.tunnel()
        t.wait(app.OPEN)
        self.assertIn(t.port, app.system.listening_ports())
        t.stop()
        self.assertFalse(t.session.alive())
        self.assertNotIn(t.port, app.system.listening_ports())

    def test_unknown_host_key_reports_the_fingerprint(self):
        st = self.tunnel(key="").wait(app.FAILED)
        self.assertEqual((st.code, st.fingerprint), ("key_unknown", self.server.fingerprint))
        self.assertEqual(self.server.count("auth-ok"), 0)

    def test_changed_host_key_never_sends_the_password(self):
        st = self.tunnel(key="SHA256:" + "A" * 43).wait(app.FAILED)
        self.assertEqual((st.code, st.fingerprint), ("key_changed", self.server.fingerprint))
        self.assertEqual(self.server.count("auth-ok"), 0)

    def test_wrong_password_is_not_retried(self):
        self.server.password = "another one"
        self.assertEqual(self.tunnel().wait(app.FAILED, app.WAITING).code, "auth")

    def test_busy_local_port_names_the_program(self):
        with socket.create_server(("127.0.0.1", 0)) as busy:
            st = self.tunnel(port=busy.getsockname()[1]).wait(app.FAILED)
        self.assertEqual(st.code, "port")
        self.assertIn("python", st.detail)

    def test_reconnects_after_a_drop(self):
        t = self.tunnel()
        t.wait(app.OPEN)
        self.server.drop_all("fin")
        t.wait(app.WAITING)
        t.wait(app.OPEN)

    def test_unknown_error_is_retried_once_it_has_worked(self):
        t = self.tunnel()
        t.wait(app.OPEN)
        attempt, calls = t.session._attempt, []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                return app.Failure("unknown", "never seen"), app.PlinkOutput(t.port), 0
            return attempt()

        t.session._attempt = flaky
        with mock.patch.object(app, "RETRY_DELAYS", (0.1,)):
            self.server.drop_all("fin")
            t.wait(app.WAITING)
            t.wait(app.WAITING)
            t.wait(app.OPEN)

    def test_no_reconnect_when_switched_off(self):
        t = self.tunnel(reconnect=False)
        t.wait(app.OPEN)
        self.server.drop_all("rst")
        self.assertEqual(t.wait(app.FAILED, app.WAITING).state, app.FAILED)

    def test_restart_waits_for_the_old_plink(self):
        first = self.tunnel()
        first.wait(app.OPEN)
        first.session.stop()
        self.tunnel(port=first.port, previous=first.session).wait(app.OPEN)

    def test_dead_display_on_the_server(self):
        t = self.tunnel()
        t.wait(app.OPEN)
        with socket.create_connection(("127.0.0.1", t.port)):
            st = t.wait(app.OPEN)
        self.assertIn("does not answer", st.detail)

    def test_password_is_not_on_the_command_line_or_left_on_disk(self):
        before = set(Path(tempfile.gettempdir()).glob("vtm-*"))
        t = self.tunnel()
        t.wait(app.OPEN)
        self.assertNotIn(app.SERVER.password, " ".join(t.session._proc.args))
        self.assertLessEqual(set(Path(tempfile.gettempdir()).glob("vtm-*")), before)

    def test_keepalives_are_sent(self):
        self.addCleanup(setattr, app, "KEEPALIVE_SECONDS", app.KEEPALIVE_SECONDS)
        app.KEEPALIVE_SECONDS = 1
        self.tunnel().wait(app.OPEN)
        before = self.server.count("ignore")
        time.sleep(3.5)
        self.assertGreaterEqual(self.server.count("ignore") - before, 2)

    @unittest.skipUnless(WINDOWS and VIEWER, "TightVNC Viewer is not installed")
    def test_real_viewer_through_the_tunnel(self):
        with FakeVncServer(password=app.SERVER.password[:8]) as vnc, tempfile.TemporaryDirectory() as home:
            port = free_port()
            self.server.forward_map[port] = vnc.port
            t = self.tunnel(port=port)
            t.wait(app.OPEN)
            self.addCleanup(setattr, app, "port_for", app.port_for)
            app.port_for = lambda disp: port
            for folder in ("AppData/Local", "AppData/Roaming", "Desktop"):
                os.makedirs(os.path.join(home, folder))
            for i, profile in enumerate(app.PROFILES.values()):
                with self.subTest(profile.title):
                    # With another user folder it leaves TightVNC's settings alone.
                    proc = subprocess.Popen(app.viewer_command(VIEWER, 102, profile, i == 1, False),
                                            env={**os.environ, "USERPROFILE": home})
                    try:
                        client = vnc.wait_for_client("ready", index=i, timeout=8)
                        self.assertTrue(client and client.auth_ok)
                    finally:
                        proc.kill()
                        proc.wait()


class Messages(unittest.TestCase):
    """Real lines of plink 0.85 and the explanation they must give."""

    def verdict(self, *lines):
        output = app.PlinkOutput(6001)
        for line in lines:
            output.feed(line)
        return output.verdict().code

    def test_known_messages(self):
        for lines, code in (
                (("Unable to open connection:", "Host does not exist"), "dns"),
                (("Unable to open connection:", "Host not found"), "dns"),
                (("FATAL ERROR: Temporary failure in name resolution",), "dns"),        # Linux
                (("FATAL ERROR: Name or service not known",), "dns"),
                (("FATAL ERROR: Network error: Broken pipe",), "dropped"),
                (("FATAL ERROR: Network error: No route to host",), "network"),
                (("FATAL ERROR: Network error: Host is down",), "network"),
                (("FATAL ERROR: Network error: Connection refused",), "refused"),
                (("FATAL ERROR: Network error: Connection timed out",), "timeout"),
                (("FATAL ERROR: Network error: Software caused connection abort",), "dropped"),
                (("FATAL ERROR: Couldn't agree a key exchange algorithm",), "crypto"),
                (("Local port 6001 forwarding to localhost:6001 failed: Network error: "
                  "Address already in use",), "port"),
                (("something new",), "unknown")):
            with self.subTest(code):
                self.assertEqual(self.verdict(*lines), code)

    def test_unknown_error_quotes_plink(self):
        output = app.PlinkOutput(6001)
        for line in ("Unable to open connection:", "Never seen before"):
            output.feed(line)
        self.assertIn("Never seen before", output.verdict().message)

    def test_refused_first_login_method_is_forgotten_once_open(self):
        self.assertEqual(self.verdict("Access denied", "Access granted",
                                      "Local port 6001 forwarding to localhost:6001"), "dropped")


class SavedSettings(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.path = Path(home.name) / "new folder" / "settings.json"
        self.settings = app.Settings(self.path)

    def test_everything_survives_a_restart(self):
        changes = {"profile": "fast", "transport": "udp", "use_rustdesk": False, "view_only": True, "fullscreen": True, "fit": False,
                   "auto_reconnect": True, "show_remote_cursor": True, "independent_pointers": True,
                   "skip_version": "1.1.0", "tailnet": {"a:1": ["SHA256:x", "100.72.4.10"]},
                   "controls": dict(shortcut="F11", opacity=40, enabled=False, size=125, auto_hide=False),
                   "names": {"103": "Office"}, "compression": {"102": False}, "screen_modes": {"103": "wolf"},
                   "user": "anna", "users": ["anna"], "passwords": {"anna": app.system.encrypt("anna", "hers")},
                   "window": {"place": "+10+20", "log": True}, "host_keys": {"a:1": "SHA256:x"},
                   "server": {"host": "a", "users": ["b"]}, "plink_path": r"C:\p.exe", "viewer_path": r"C:\v.exe"}
        self.assertEqual(set(changes), set(app.Settings.DEFAULTS))      # none forgotten here
        for key, value in changes.items():
            self.settings[key] = value
        self.assertEqual(app.Settings(self.path).data, changes)
        self.assertEqual(app.Settings(self.path).login(), ("anna", "hers"))

    def test_other_password_is_not_readable_in_the_file(self):
        self.settings["passwords"] = {"dalton": app.system.encrypt("dalton", "pässword-of-dalton")}
        text = self.path.read_text(encoding="utf-8")
        if text.count("plain:"):        # no keyring on this Linux: the file is for this account only
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        else:
            self.assertNotIn("word-of-dalton", text)
        self.assertEqual(app.Settings(self.path).password("dalton"), "pässword-of-dalton")
        self.assertEqual(app.Settings(self.path).password("tester"), app.SERVER.password)

    def test_damaged_file_falls_back_to_the_usual_values(self):
        self.path.parent.mkdir()
        for text in ("", "[]", "{broken", '{"users": [1, "-x", "a b", "ok"], "user": "a b", "compression": 3, '
                     '"passwords": {"ok": "not base64!"}, "window": []}'):
            self.path.write_text(text, encoding="utf-8")
            settings = app.Settings(self.path)
            self.assertEqual((settings.user(), settings.login()), ("", ("tester", app.SERVER.password)))
            self.assertEqual((settings["compression"], settings["window"]), ({}, {}))
            self.assertEqual(settings.password("ok"), app.SERVER.password)
        self.assertEqual(settings.users(), ["tester", "dalton", "ok"])

    def test_failed_save_is_noticed(self):
        self.path.parent.write_text("a file where the folder should be")
        self.settings["profile"] = "fast"
        self.assertTrue(self.settings.problem)
        self.assertEqual(self.settings["profile"], "fast")


class Unchanged(unittest.TestCase):
    """The remaining displays must keep their original numbers and ports."""

    def test_connection(self):
        self.assertEqual(ORIGINAL, {
            "TVNVIEWER": r"C:\Program Files\TightVNC\tvnviewer.exe",
            "DISPLAYS": [102, 103, 104, 105]})
        self.assertEqual([app.port_for(d) for d in ORIGINAL["DISPLAYS"]], [6002, 6003, 6004, 6005])


if __name__ == "__main__":
    unittest.main(verbosity=2)
