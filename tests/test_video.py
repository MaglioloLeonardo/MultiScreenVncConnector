"""Tests of Video mode: the real plink and window, a fake server that sends a real H.264 stream.

They need PyAV and pygame-ce. RustDesk is not involved.
"""
import json
import sys
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from test_tunnel import app, tearDownModule         # noqa: E402, F401
import test_window                                  # noqa: E402

LIBRARIES = not app.video_libraries_missing()
WM_CLOSE, WM_KEYDOWN, WM_KEYUP, WM_CHAR, WM_MOUSEMOVE, WM_LBUTTONDOWN = 0x10, 0x100, 0x101, 0x102, 0x200, 0x201
ORANGE = 235, 120, 20


def h264_stream(size, color=ORANGE):
    """A function for the fake SSH server: what ffmpeg would send, one plain color."""
    def run(command, stdout, write_stderr):
        import av
        write_stderr("VTM:nvenc\n")
        frame = av.VideoFrame(*size, "rgb24")
        plane = frame.planes[0]
        plane.update((bytes(color) * size[0]).ljust(plane.line_size, b"\0") * size[1])
        with av.open(stdout, "w", format="flv", options={"flvflags": "no_duration_filesize"}) as out:
            stream = out.add_stream("libx264", rate=30)
            stream.width, stream.height, stream.pix_fmt = *size, "yuv420p"
            stream.options = {"tune": "zerolatency", "preset": "ultrafast"}
            stream.time_base = Fraction(1, 30)
            for i in range(30 * 60):
                picture = frame.reformat(format="yuv420p")
                picture.pts, picture.time_base = i, Fraction(1, 30)
                for packet in stream.encode(picture):
                    out.mux(packet)
                stdout.flush()
                time.sleep(1 / 30)
        return 0
    return run


@unittest.skipUnless(LIBRARIES, "PyAV and pygame-ce are needed")
class Video(test_window.Window):
    COMPRESSION = True

    def setUp(self):
        super().setUp()
        self.server.run_command = h264_stream((480, 270))
        # The other process has to use the made-up credentials of the tests too.
        patch = mock.patch.object(app, "video_command", lambda options: [
            sys.executable, "-B", str(HERE / "test_video.py"), "--video", json.dumps(options)])
        patch.start()
        self.addCleanup(patch.stop)

    def open(self, disp=101):
        """Click Open screen and wait for the picture. Returns the window."""
        self.window.rows[disp].screen.invoke()
        self.until(lambda: "fps" in self.title(disp), timeout=20)
        return self.hwnd(disp)

    def windows(self, disp=101):
        screen = self.window._screen(disp)
        return [w for w in app.windows_of(screen.proc.pid) if app._user32.IsWindowVisible(w[0])] \
            if screen and screen.compressed else []

    def hwnd(self, disp=101):
        return self.windows(disp)[0][0]

    def title(self, disp=101):
        return next((t for _, _, t in self.windows(disp)), "")

    def pixel(self, hwnd, x, y):
        gdi, user = app.ctypes.windll.gdi32, app._user32
        user.GetDC.restype = app.ctypes.c_void_p
        dc = user.GetDC(app.wintypes.HWND(hwnd))
        value = gdi.GetPixel(app.ctypes.c_void_p(dc), x, y)
        user.ReleaseDC(app.wintypes.HWND(hwnd), app.ctypes.c_void_p(dc))
        return value & 255, value >> 8 & 255, value >> 16 & 255

    def post(self, hwnd, message, wparam=0, lparam=0):
        app._user32.PostMessageW(app.wintypes.HWND(hwnd), message, app.ctypes.c_void_p(wparam),
                                 app.ctypes.c_void_p(lparam))

    def test_one_click_shows_the_picture(self):
        self.settings["names"] = {"101": "Office"}
        hwnd = self.open()
        self.assertRegex(self.title(), r"Display :101 Office - 480x270 - NVIDIA GPU - \d+ fps, [\d.]+ Mbit/s")
        self.assertIn("Screen open, compressed.", self.window.describe(101)[1])
        command, = [detail for _, name, detail in self.server.events if name == "exec"]
        self.assertIn("-video_size 480x270", command)
        self.assertIn(f"-cq {app.PROFILES['slow'].quality} ", command)
        self.assertIn(f"-maxrate {app.PROFILES['slow'].mbit}M ", command)
        near = lambda: all(abs(a - b) < 12 for a, b in zip(self.pixel(hwnd, 200, 100), ORANGE))
        self.until(near)
        first = self.window.screens[101]
        self.window.rows[101].screen.invoke()       # already open: it comes to the front, no other opens
        self.assertIs(self.window.screens[101], first)

    def test_mouse_and_keyboard_reach_the_server(self):
        hwnd = self.open()
        client = self.vnc.clients[-1]
        self.assertTrue(client.auth_ok and client.shared)
        self.post(hwnd, WM_KEYDOWN, 0x70, 0x003B0001)               # F1
        self.post(hwnd, WM_KEYUP, 0x70, 0xC03B0001)
        self.until(lambda: (0, 0xFFBE) in client.keys)
        self.assertEqual(client.keys[:2], [(1, 0xFFBE), (0, 0xFFBE)])
        self.post(hwnd, WM_MOUSEMOVE, 0, 100 << 16 | 200)
        self.until(lambda: client.pointer_events)                   # where depends on the real mouse
        self.assertEqual(client.update_requests, 0)                 # images come only from the stream

    def test_pointer_position_follows_the_size_of_the_window(self):
        from video_window import VideoOptions, VideoWindow
        window = VideoWindow(VideoOptions(101, 0, ""), 0, None)
        window.width, window.height, window.view = 1920, 1080, (0, 60, 960, 540)
        window.rfb = mock.Mock()
        for mouse, there in (((480, 330), (960, 540)), ((0, 0), (0, 0)), ((5000, 5000), (1919, 1079))):
            window.point(mouse)
            self.assertEqual(window.rfb.pointer.call_args.args, (*there, 0))

    def test_view_only_sends_nothing(self):
        self.settings["view_only"] = True
        hwnd = self.open()
        self.post(hwnd, WM_KEYDOWN, 0x70, 0x003B0001)
        self.post(hwnd, WM_MOUSEMOVE, 0, 100 << 16 | 200)
        end = time.monotonic() + 1.5
        self.until(lambda: time.monotonic() > end)
        client = self.vnc.clients[-1]
        self.assertEqual((client.keys, client.pointer_events, client.cut_text_lengths), ([], 0, []))

    def test_compression_is_on_until_it_is_turned_off(self):
        self.settings["compression"] = {}
        self.restart()
        self.assertTrue(all(row.compression.get() for row in self.window.rows.values()))
        self.open()

    def test_comes_back_after_a_drop(self):
        self.open()
        first = self.window.screens[101].proc
        self.server.drop_all("fin")
        self.until(lambda: self.states()[0] == app.WAITING)
        self.assertIsNotNone(first.wait(2))
        self.until(lambda: "fps" in self.title(), timeout=25)

    def test_switch_changes_an_open_screen_in_the_same_place(self):
        hwnd = self.open()
        kind, place = app.window_place(self.window.screens[101].proc.pid)
        place.normal.left, place.normal.right = place.normal.left + 83, place.normal.right + 83
        app.set_window_place(self.window.screens[101].proc.pid, kind, place)
        self.window.rows[101].switch.invoke()               # off: TightVNC
        self.until(lambda: self.window._screen(101) and not self.window.screens[101].compressed
                   and app.window_place(self.window.screens[101].proc.pid))
        self.until(lambda: not self.window.screens[101].place)
        self.assertEqual(self.window.describe(101)[1].split(". ")[1], "Screen open.")
        now = app.window_place(self.window.screens[101].proc.pid)[1].normal
        self.assertEqual((now.left, now.top), (place.normal.left, place.normal.top))
        self.assertFalse(app._user32.IsWindow(hwnd))
        self.window.rows[101].switch.invoke()               # and on again
        self.until(lambda: "fps" in self.title(), timeout=20)
        self.until(lambda: not self.window.screens[101].place)
        now = app.window_place(self.window.screens[101].proc.pid)[1].normal
        self.assertEqual((now.left, now.top), (place.normal.left, place.normal.top))
        self.assertEqual(self.server.count("auth-ok"), 3)   # the tunnel was never touched

    def test_another_user_reaches_the_video_too(self):
        self.server.user, self.server.password = "dalton", "of dalton"
        self.settings["passwords"] = {"dalton": app.encrypt("of dalton")}
        self.window.use_user("dalton")
        self.open()

    def test_closing_the_window_ends_plink_and_the_remote_command(self):
        hwnd = self.open()
        proc = self.window.screens[101].proc
        self.assertEqual(len(self.server.connections), 2)
        self.post(hwnd, WM_CLOSE)
        self.assertEqual(proc.wait(5), 0)
        self.until(lambda: len(self.server.connections) == 1)       # only the tunnel is left
        self.assertEqual(self.states()[0], app.OPEN)
        self.assertNotIn("Screen open", self.window.describe(101)[1])

    def test_killing_the_video_process_ends_its_plink(self):
        self.open()
        self.window.rows[101].tunnel.invoke()
        self.until(lambda: not self.server.connections)

    def test_new_speed_reaches_the_video(self):
        self.open()
        self.window.speed_buttons["fast"].invoke()
        self.until(lambda: self.server.count("exec") == 2 and "fps" in self.title(), timeout=20)
        command = [detail for _, name, detail in self.server.events if name == "exec"][1]
        self.assertIn(f"-maxrate {app.PROFILES['fast'].mbit}M ", command)

    def test_error_on_the_server_is_explained(self):
        def no_screen(command, stdout, write_stderr):
            write_stderr("VTM:noscreen\nScreen wanted: :101\nScreens present: X0\n")
            return 4
        self.server.run_command = no_screen
        self.window.rows[101].screen.invoke()
        text = self.box_text()
        self.assertIn("there is no screen to capture", text)
        self.assertIn("Screens present: X0", text)
        self.assertNotIn("channel", text)                           # nothing of plink's own chatter
        self.assertIn("Open the display without compression?", text)
        WM_COMMAND, IDYES = 0x0111, 6
        self.post(self.box, WM_COMMAND, IDYES)
        self.until(lambda: any(c.state == "ready" for c in self.vnc.clients))
        self.assertFalse(self.window.screens[101].compressed or self.window.rows[101].compression.get())
        self.assertEqual(app.Settings(self.settings.path)["compression"]["101"], False)

    def box_text(self):
        """Wait for the error message and read it."""
        self.until(lambda: any(kind == "#32770" for _, kind, _ in self.windows()), timeout=20)
        self.box = box = next(h for h, kind, _ in self.windows() if kind == "#32770")
        texts = []

        @app._WNDENUMPROC
        def visit(hwnd, _):
            text = app.ctypes.create_unicode_buffer(1024)
            app._user32.GetWindowTextW(hwnd, text, 1024)
            texts.append(text.value)
            return True
        app._user32.EnumChildWindows(app.wintypes.HWND(box), visit, 0)
        return "\n".join(texts)

    def logins(self):
        return [detail.split()[-1] for _, name, detail in self.server.events if name == "auth-ok"]

    def screen_of(self, owner):
        """The server lets only that user capture the screen, as X does."""
        def run(command, stdout, write_stderr):
            if self.logins()[-1] == owner:
                return h264_stream((480, 270))(command, stdout, write_stderr)
            write_stderr(f"VTM:denied {owner}\nAuthorization required, but no authorization protocol specified\n")
            return 5
        self.server.run_command = run

    def test_display_of_another_user_is_captured_as_that_user(self):
        self.server.other_users = {"dalton": "of dalton"}
        self.settings["passwords"] = {"dalton": app.encrypt("of dalton")}
        self.screen_of("dalton")
        self.open()
        self.assertIn(" NVIDIA GPU as dalton - ", self.title())
        self.assertEqual(self.logins(), ["tester", "tester", "dalton"])
        self.until(lambda: len(self.server.connections) == 2)       # the refused attempt is closed
        self.assertEqual(self.settings.user(), "tester")            # the choice stays the user's

    def test_display_of_an_unknown_user_is_explained(self):
        self.screen_of("zoe")
        self.window.rows[101].screen.invoke()
        text = self.box_text()
        self.assertIn("does not let tester capture", text)
        self.assertIn("choose or add zoe", text)
        self.assertEqual(self.logins(), ["tester", "tester"])    # nobody else was tried

    def test_password_is_not_on_the_command_line_or_left_on_disk(self):
        import tempfile
        self.open()
        screen = self.window.screens[101]
        self.assertNotIn(app.SSH_PASS, " ".join(screen.proc.args))
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("vtm-*")), [])

    def test_tunnel_of_another_program_is_not_enough(self):
        self.window.foreign = {102: 7}
        with mock.patch.object(app.TunnelManagerApp, "scan_ports"), \
                mock.patch.object(app.messagebox, "askyesno", return_value=False) as ask:
            self.window.rows[102].screen.invoke()
            self.assertIn("close that tunnel", ask.call_args.args[1])
            self.assertTrue(self.window.compressed(102) and not self.window._screen(102))
            ask.return_value = True                                 # without compression it is enough
            self.window.rows[102].screen.invoke()
        self.assertFalse(self.window.compressed(102) or self.window.screens[102].compressed)


# The tests of the plain window are in test_window.py: here only those of compression.
for name in dir(test_window.Window):
    if name.startswith("test_") and name not in vars(Video):
        setattr(Video, name, None)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--video"]:
        sys.exit(app.run_video(json.loads(sys.argv[2])))
    else:
        unittest.main(verbosity=2)
