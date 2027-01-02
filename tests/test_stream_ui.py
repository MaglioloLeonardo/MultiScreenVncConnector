"""Exercise the actual Tk widgets without SSH connections or viewers."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


@unittest.skipUnless(sys.platform == "win32" or os.environ.get("DISPLAY"), "Requires Tk and a desktop")
class StreamUI(unittest.TestCase):
    def setUp(self):
        from test_tunnel import app

        self.app = app
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        for patch in (mock.patch.object(app, "missing_tools", return_value=[]),
                      mock.patch.multiple(app.TunnelManagerApp, scan_ports=mock.DEFAULT, _find_server=mock.DEFAULT,
                                          _later=mock.DEFAULT, _repeat=mock.DEFAULT, open_setup=mock.DEFAULT)):
            patch.start()
            self.addCleanup(patch.stop)
        self.root = app.tk.Tk()
        self.addCleanup(self.root.destroy)
        self.errors = []
        self.root.report_callback_exception = lambda *exc: self.errors.append(exc)
        self.settings = app.Settings(Path(home.name) / "settings.json")
        self.win = app.TunnelManagerApp(self.root, self.settings)

    def tearDown(self):
        self.assertFalse(self.errors)

    def test_select_individual_and_all(self):
        win, app = self.win, self.app
        self.assertEqual(win.all_mode.get(), "auto")
        self.assertIn("Wolf", win.transport_note.cget("text"))
        for index, key in enumerate(app.VIDEO_MODES):
            win.all_menu.invoke(index)
            self.assertTrue(all(row.mode.get() == key for row in win.rows.values()))
            self.assertEqual(win.all_mode.get(), key)
            self.assertEqual(win.compressed(103), key != "raw")
        row = win.rows[103]
        row.video_menu.invoke(list(app.VIDEO_MODES).index("wolf"))
        self.assertEqual(win.video_mode(103), "wolf")
        self.assertEqual(win.video_mode(104), "raw")
        self.assertEqual(win.all_mode.get(), "")
        self.assertTrue(row.video_button.winfo_ismapped())
        win.settings = app.Settings(self.settings.path)
        self.assertEqual(win.video_mode(103), "wolf")
        self.assertEqual(win.video_mode(104), "raw")
        win.all_menu.invoke(0)
        self.assertTrue(all(win.video_mode(d) == "auto" for d in app.DISPLAYS))
        self.assertEqual(app.Settings(self.settings.path)["screen_modes"], {})

    def test_toolbar_and_table_stay_aligned(self):
        win, root = self.win, self.root
        row = win.rows[103]
        win.route.rustdesk.proc = mock.Mock()
        with mock.patch.object(win.route.rustdesk, "can_hide", return_value=False):
            win.render()
            root.update()
        for button in (win.update_button, win.rustdesk_button):
            self.assertTrue(button.winfo_ismapped())
            self.assertEqual(button.winfo_rooty(), win.programs_button.winfo_rooty())
            self.assertEqual(button.winfo_height(), win.programs_button.winfo_height())
        canvas = win.table_canvas
        initial = root.winfo_width(), root.winfo_height()
        self.assertEqual(canvas.yview(), (0.0, 1.0))
        self.assertEqual(canvas.xview(), (0.0, 1.0))
        first = row.screen.winfo_rooty()
        columns = win.table.winfo_width()
        for _ in range(3):
            win.viewers = {d: ("alice", "bob") for d in self.app.DISPLAYS}
            with mock.patch.object(win, "media_label", return_value="Wolf · UDP"):
                win.render()
                root.update()
                self.assertEqual(row.route.cget("text"), "Wolf · UDP")
                self.assertIn("alice, bob", row.viewers.cget("text"))
                canvas.event_generate("<MouseWheel>", delta=-120)
                root.update()
                self.assertEqual(canvas.yview(), (0.0, 1.0))
                self.assertEqual(row.screen.winfo_rooty(), first)
            win.render()
            root.update()
            self.assertEqual(row.screen.winfo_rooty(), first)
        root.geometry(f"{initial[0]}x{initial[1]-80}")
        root.update()
        self.assertLess(canvas.yview()[1], 1)
        self.assertEqual(win.table.winfo_width(), columns)
        canvas.event_generate("<MouseWheel>", delta=-120)
        root.update()
        self.assertGreater(canvas.yview()[0], 0)
        root.geometry("%dx%d" % initial)
        root.update()
        self.assertEqual(canvas.yview(), (0.0, 1.0))
        self.assertEqual(row.screen.winfo_rooty(), first)
