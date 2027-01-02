"""Viewer controls on SDL's in-memory display. No server, login or real desktop."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_tunnel import app
from video_window import VideoOptions, VideoWindow
from viewer_controls import Toolbar, capture_key, preferences, position_file


class Settings(unittest.TestCase):
    def test_windows_and_x11_capture(self):
        for alt in (8, 0x20000):
            self.assertEqual(capture_key("Return", alt | 4), "Ctrl+Alt+Enter")
        self.assertEqual(capture_key("f", 5), "Ctrl+Shift+F")
        self.assertEqual(capture_key("F11", 0), "F11")
        self.assertEqual(capture_key("Escape", 0), "Esc")
        for key, state in [("c", 0), ("Control_L", 4), ("F4", 8)]:
            self.assertIsNone(capture_key(key, state))
        cfg = preferences(dict(opacity=-30, size=1000, shortcut="a", auto_hide="on"))
        self.assertEqual(cfg, dict(opacity=20, size=100, shortcut="Ctrl+Alt+Enter", enabled=True, auto_hide=True))

    def test_only_switch_external_viewers(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(app, "TIGHTVNC", True):
            win = app.TunnelManagerApp.__new__(app.TunnelManagerApp)
            win.settings = app.Settings(Path(home) / "settings.json")
            win.settings["controls"] = dict(enabled=False)
            win.screens = {102: mock.Mock(internal=False), 103: mock.Mock(internal=True)}
            win._screen = win.screens.get
            win._reopen = mock.Mock()
            self.assertFalse(app.builtin_viewer(win.settings, False))
            win._control_changed("shortcut", "F11")
            self.assertTrue(app.builtin_viewer(win.settings, False))
            win._reopen.assert_called_once_with([102])
            win.screens[102].internal = True
            win._control_changed("opacity", 35)
            win._reopen.assert_called_once()
            self.assertEqual(app.Settings(win.settings.path)["controls"]["opacity"], 35)


@unittest.skipIf(app.video_libraries_missing(), "Needs pygame-ce and PyAV")
class Controls(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, SDL_VIDEODRIVER="dummy")
        env.start()
        self.addCleanup(env.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = app.Settings(Path(folder.name) / "settings.json")
        self.settings["profile"] = "fast"
        self.window = w = VideoWindow(VideoOptions(102, 6002, "", settings=str(self.settings.path)), 6002, None)
        self.bar = w.toolbar
        self.pg = pg = w.pg
        pg.display.init()
        self.addCleanup(pg.quit)
        w.rfb = mock.Mock()
        w.width, w.height = self.size = (460, 310)
        w.open_window()
        w.view = (0, 0, *self.size)

    def send(self, kind, **data):
        self.window.on_input(self.pg.event.Event(kind, **data))

    def test_default_and_live_shortcut_repeat_and_window_geometry(self):
        w, pg = self.window, self.pg
        before = pg.display.get_window_position()
        self.send(pg.KEYDOWN, key=pg.K_RETURN, scancode=40, mod=pg.KMOD_CTRL | pg.KMOD_ALT)
        self.assertTrue(w.full)
        self.send(pg.KEYDOWN, key=pg.K_RETURN, scancode=40, mod=pg.KMOD_CTRL | pg.KMOD_ALT)
        self.assertTrue(w.full)
        self.send(pg.KEYUP, key=pg.K_RETURN, scancode=40)
        self.settings["controls"] = dict(shortcut="F11", enabled=False)
        self.bar.tick(self.size, time.monotonic() + 1)
        self.send(pg.KEYDOWN, key=pg.K_F11, scancode=68, mod=pg.KMOD_CAPS)
        self.send(pg.KEYUP, key=pg.K_F11, scancode=68)
        self.assertFalse(w.full)
        self.assertFalse(self.bar.config["enabled"])
        self.assertEqual(w.screen.get_size(), self.size)
        self.assertEqual(pg.display.get_window_position(), before)
        w.rfb.key.assert_not_called()

    def test_local_drag_is_private_and_resets_independently_of_settings(self):
        bar, w, pg = self.bar, self.window, self.pg
        original = self.settings.path.read_bytes()
        rect = bar.rect(self.size)
        self.assertEqual(rect.bottomright, (446, 296))
        self.send(pg.MOUSEBUTTONDOWN, button=1, pos=(rect.left+10, rect.centery))
        w.motion((0, 0))
        self.send(pg.MOUSEBUTTONUP, button=1, pos=(0, 0))
        self.assertEqual(bar.anchor, (0., 0.))
        self.assertEqual(bar.rect((920, 620)).topleft, (14, 14))
        self.assertEqual(Toolbar(pg, self.settings.path, 102).anchor, (0., 0.))
        self.assertEqual(Toolbar(pg, self.settings.path, 103).anchor, (1., 1.))
        self.assertEqual(original, self.settings.path.read_bytes())
        position_file(self.settings.path, 102).unlink()
        bar.tick(self.size, time.monotonic() + 1)
        self.assertEqual(bar.anchor, (1., 1.))
        w.rfb.pointer.assert_not_called()

    def test_minimize_and_toggle_do_not_send_input(self):
        w, pg = self.window, self.pg
        rect = self.bar.rect(self.size)
        with mock.patch.object(pg.display, "iconify") as minimize:
            for kind in (pg.MOUSEBUTTONDOWN, pg.MOUSEBUTTONUP):
                self.send(kind, button=1, pos=rect.center)
            minimize.assert_called_once()
        with mock.patch.object(w, "toggle_fullscreen") as toggle:
            for kind in (pg.MOUSEBUTTONDOWN, pg.MOUSEBUTTONUP):
                self.send(kind, button=1, pos=(rect.right-10, rect.centery))
            toggle.assert_called_once()
        w.rfb.pointer.assert_not_called()

    def test_drag_from_remote_can_end_over_controls(self):
        w, pg = self.window, self.pg
        self.send(pg.MOUSEBUTTONDOWN, button=1, pos=(20, 20))
        end = self.bar.rect(self.size).center
        w.motion(end)
        self.send(pg.MOUSEBUTTONUP, button=1, pos=end)
        w.rfb.pointer.assert_called_with(*end, 0)
        self.assertFalse(w.buttons)

    def test_auto_hide_opacity_and_live_size(self):
        bar = self.bar
        t = time.monotonic()
        bar.tick(self.size, t+3)
        self.assertTrue(bar.compact)
        bar.move(bar.rect(self.size).center, self.size)
        bar.tick(self.size, t+3.1)
        self.assertFalse(bar.compact)
        surface = self.pg.Surface(self.size)
        pos = bar.rect(self.size).left + 26, bar.rect(self.size).top + 8
        bar.draw(surface, False)
        bright = sum(surface.get_at(pos)[:3])
        self.assertGreater(bright, 0)
        bar.move((0, 0), self.size)
        self.settings["controls"] = dict(opacity=20, auto_hide=False)
        bar.tick(self.size, t+4)
        surface.fill("black")
        bar.draw(surface, False)
        self.assertLess(sum(surface.get_at(pos)[:3]), bright / 2)
        self.settings["controls"] = dict(size=150, auto_hide=False)
        bar.tick(self.size, t+5)
        self.assertEqual(bar.rect(self.size).w, 153)
        bar.tick(self.size, t+10)
        self.assertFalse(bar.compact)
        self.assertTrue(self.pg.Rect(0, 0, 80, 55).contains(bar.rect((80, 55))))
