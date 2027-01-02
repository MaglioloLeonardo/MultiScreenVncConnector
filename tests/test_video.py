"""Tests of Video mode: the real plink and window, a fake server that sends a real H.265 stream.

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
from desktop import (answer_yes, close, corner, main_video, move_mouse, moved, pixel, press_f1,      # noqa: E402
                     question, shown)
from test_tunnel import app, tearDownModule         # noqa: E402, F401
import test_window                                  # noqa: E402

LIBRARIES = not app.video_libraries_missing()
ORANGE = 235, 120, 20


def hevc_stream(size, color=ORANGE):
    """A function for the fake SSH server: what ffmpeg would send, one plain color."""
    def run(command, stdout, write_stderr):
        import av
        write_stderr("VTM:nvenc\n")
        frame = av.VideoFrame(*size, "rgb24")
        plane = frame.planes[0]
        plane.update((bytes(color) * size[0]).ljust(plane.line_size, b"\0") * size[1])
        with av.open(stdout, "w", format="hevc") as out:
            stream = out.add_stream("libx265", rate=30)
            stream.width, stream.height, stream.pix_fmt = *size, "yuv420p"
            stream.options = {"tune": "zerolatency", "preset": "ultrafast",
                              "x265-params": "pools=2:log-level=error"}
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
        self.settings["transport"] = "legacy"
        self.server.run_command = hevc_stream((480, 270))

    def open(self, disp=102):
        """Click Open screen and wait for the picture. Returns the window."""
        self.window.rows[disp].screen.invoke()
        self.until(lambda: "fps" in self.title(disp), timeout=20)
        return self.hwnd(disp)

    def windows(self, disp=102):
        screen = self.window._screen(disp)
        return shown(screen.proc.pid) if screen and screen.compressed else []

    def hwnd(self, disp=102):
        return self.windows(disp)[0][0]

    def title(self, disp=102):
        return next((t for _, _, t in self.windows(disp)), "")

    def test_one_click_shows_the_picture(self):
        self.settings["names"] = {"102": "Office"}
        hwnd = self.open()
        self.assertRegex(self.title(), r"Display :102 Office - 480x270 - H[.]265 - NVIDIA GPU - \d+ fps, [\d.]+ Mbit/s")
        self.assertIn("Screen open, compressed.", self.window.describe(102)[1])
        command, = [detail for _, name, detail in self.server.events if name == "exec"]
        self.assertIn("-video_size 480x270", command)
        self.assertIn(f"-cq {app.PROFILES['slow'].quality} ", command)
        self.assertIn(f"-maxrate {app.PROFILES['slow'].mbit}M ", command)
        near = lambda: all(abs(a - b) < 12 for a, b in zip(pixel(hwnd, 200, 100), ORANGE))
        self.until(near)
        first = self.window.screens[102]
        self.window.rows[102].screen.invoke()       # already open: it comes to the front, no other opens
        self.assertIs(self.window.screens[102], first)

    def test_mouse_and_keyboard_reach_the_server(self):
        hwnd = self.open()
        client = self.vnc.clients[-1]
        self.assertTrue(client.auth_ok and client.shared)
        press_f1(hwnd)
        self.until(lambda: (0, 0xFFBE) in client.keys)
        self.assertEqual(client.keys[:2], [(1, 0xFFBE), (0, 0xFFBE)])
        move_mouse(hwnd, 200, 100)
        self.until(lambda: client.pointer_events)                   # where depends on the real mouse
        self.assertEqual(client.update_requests, 0)                 # images come only from the stream

    def test_pointer_position_follows_the_size_of_the_window(self):
        from video_window import VideoOptions, VideoWindow
        window = VideoWindow(VideoOptions(102, 0, ""), 0, None)
        window.width, window.height, window.view = 1920, 1080, (0, 60, 960, 540)
        window.rfb = mock.Mock()
        for mouse, there in (((480, 330), (960, 540)), ((0, 0), (0, 0)), ((5000, 5000), (1919, 1079))):
            window.point(mouse)
            self.assertEqual(window.rfb.pointer.call_args.args, (*there, 0))

    def test_view_only_sends_nothing(self):
        self.settings["view_only"] = True
        hwnd = self.open()
        press_f1(hwnd)
        move_mouse(hwnd, 200, 100)
        end = time.monotonic() + 1.5
        self.until(lambda: time.monotonic() > end)
        client = self.vnc.clients[-1]
        self.assertEqual((client.keys, client.pointer_events, client.cut_text_lengths), ([], 0, []))

    def test_compression_is_on_until_it_is_turned_off(self):
        self.settings["compression"] = {}
        self.restart()
        self.assertTrue(all(self.window.compressed(d) for d in self.window.rows))
        self.open()

    def test_comes_back_after_a_drop(self):
        self.settings["auto_reconnect"] = True
        self.open()
        first = self.window.screens[102].proc
        self.server.drop_all("fin")
        self.until(lambda: self.states()[0] == app.WAITING)
        self.assertIsNotNone(first.wait(2))
        self.until(lambda: "fps" in self.title(), timeout=25)

    def test_switch_changes_an_open_screen_in_the_same_place(self):
        self.open()
        first = self.window.screens[102].proc
        kind, place = app.system.window_place(self.window.screens[102].proc.pid)
        place = moved(place, 83)
        app.system.set_window_place(self.window.screens[102].proc.pid, kind, place)
        self.window.rows[102].video_menu.invoke(list(app.VIDEO_MODES).index("raw"))
        self.until(lambda: self.window._screen(102) and not self.window.screens[102].compressed
                   and app.system.window_place(self.window.screens[102].proc.pid))
        self.until(lambda: not self.window.screens[102].place)
        self.assertEqual(self.window.describe(102)[1].split(". ")[1], "Screen open.")
        self.assertEqual(corner(app.system.window_place(self.window.screens[102].proc.pid)[1]), corner(place))
        self.assertIsNotNone(first.poll())
        self.window.rows[102].video_menu.invoke(list(app.VIDEO_MODES).index("legacy"))
        self.until(lambda: "fps" in self.title(), timeout=20)
        self.until(lambda: not self.window.screens[102].place)
        self.assertEqual(corner(app.system.window_place(self.window.screens[102].proc.pid)[1]), corner(place))
        self.assertEqual(self.server.count("auth-ok"), 3)   # the tunnel was never touched

    def test_another_user_reaches_the_video_too(self):
        self.server.user, self.server.password = "dalton", "of dalton"
        self.settings["passwords"] = {"dalton": app.system.encrypt("dalton", "of dalton")}
        self.window.use_user("dalton")
        self.open()

    def test_closing_the_window_ends_plink_and_the_remote_command(self):
        hwnd = self.open()
        proc = self.window.screens[102].proc
        self.assertEqual(len(self.server.connections), 2)
        close(hwnd)
        self.assertEqual(proc.wait(5), 0)
        self.until(lambda: len(self.server.connections) == 1)       # only the tunnel is left
        self.assertEqual(self.states()[0], app.OPEN)
        self.assertNotIn("Screen open", self.window.describe(102)[1])

    def test_killing_the_video_process_ends_its_plink(self):
        self.open()
        self.window.rows[102].tunnel.invoke()
        self.until(lambda: not self.server.connections)

    def test_new_speed_reaches_the_video(self):
        self.open()
        self.window.speed_buttons["fast"].invoke()
        self.until(lambda: self.server.count("exec") == 2 and "fps" in self.title(), timeout=20)
        command = [detail for _, name, detail in self.server.events if name == "exec"][1]
        self.assertIn(f"-maxrate {app.PROFILES['fast'].mbit}M ", command)

    def test_error_on_the_server_is_explained(self):
        def no_screen(command, stdout, write_stderr):
            write_stderr("VTM:noscreen\nScreen wanted: :102\nScreens present: X0\n")
            return 4
        self.server.run_command = no_screen
        self.window.rows[102].screen.invoke()
        text = self.box_text()
        self.assertIn("there is no screen to capture", text)
        self.assertIn("Screens present: X0", text)
        self.assertNotIn("channel", text)                           # nothing of plink's own chatter
        self.assertIn("Open the display without compression?", text)
        answer_yes(self.window.screens[102].proc.pid)
        self.until(lambda: any(c.state == "ready" for c in self.vnc.clients))
        self.assertFalse(self.window.screens[102].compressed or self.window.compressed(102))
        self.assertEqual(app.Settings(self.settings.path)["compression"]["102"], False)

    def box_text(self):
        """Wait for the error message and read it."""
        self.until(lambda: self.window._screen(102) and question(self.window.screens[102].proc.pid), timeout=20)
        return question(self.window.screens[102].proc.pid)

    def logins(self):
        return [detail.split()[-1] for _, name, detail in self.server.events if name == "auth-ok"]

    def screen_of(self, owner):
        """The server lets only that user capture the screen, as X does."""
        def run(command, stdout, write_stderr):
            if self.logins()[-1] == owner:
                return hevc_stream((480, 270))(command, stdout, write_stderr)
            write_stderr(f"VTM:denied {owner}\nAuthorization required, but no authorization protocol specified\n")
            return 5
        self.server.run_command = run

    def test_display_of_another_user_is_captured_as_that_user(self):
        self.server.other_users = {"dalton": "of dalton"}
        self.settings["passwords"] = {"dalton": app.system.encrypt("dalton", "of dalton")}
        self.screen_of("dalton")
        self.open()
        self.assertIn(" NVIDIA GPU as dalton - ", self.title())
        self.assertEqual(self.logins(), ["tester", "tester", "dalton"])
        self.until(lambda: len(self.server.connections) == 2)       # the refused attempt is closed
        self.assertEqual(self.settings.user(), "tester")            # the choice stays the user's

    def test_display_of_an_unknown_user_is_explained(self):
        self.screen_of("zoe")
        self.window.rows[102].screen.invoke()
        text = self.box_text()
        self.assertIn("does not let tester capture", text)
        self.assertIn("choose or add zoe", text)
        self.assertEqual(self.logins(), ["tester", "tester"])    # nobody else was tried

    def test_password_is_not_on_the_command_line_or_left_on_disk(self):
        import tempfile
        self.open()
        screen = self.window.screens[102]
        self.assertNotIn(app.SERVER.password, " ".join(screen.proc.args))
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
        sys.exit(main_video(app, json.loads(sys.argv[2])))
    else:
        unittest.main(verbosity=2)
