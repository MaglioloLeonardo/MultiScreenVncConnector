"""Transport selection in the real Tk window with no SSH connections or viewers."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


@unittest.skipUnless(sys.platform == "win32" or os.environ.get("DISPLAY"), "Requires Tk and a desktop")
class StreamUI(unittest.TestCase):
    def test_select_transport_and_show_actual_route(self):
        from test_tunnel import app

        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(app, "missing_tools", return_value=[]), \
                mock.patch.multiple(app.TunnelManagerApp, scan_ports=mock.DEFAULT, _find_server=mock.DEFAULT,
                                    _later=mock.DEFAULT, _repeat=mock.DEFAULT, open_setup=mock.DEFAULT):
            root = app.tk.Tk()
            errors = []
            root.report_callback_exception = lambda *exc: errors.append(exc)
            settings = app.Settings(Path(home) / "settings.json")
            try:
                win = app.TunnelManagerApp(root, settings)
                self.assertEqual(win.transport_var.get(), "auto")
                self.assertIn("Wolf", win.transport_note.cget("text"))
                for key in ("wolf", "udp", "legacy", "auto"):
                    button = win.transport_buttons[key]
                    self.assertTrue(button.winfo_ismapped())
                    button.invoke()
                    self.assertEqual(settings["transport"], key)
                    self.assertTrue(button.instate(["selected"]))
                row = win.rows[102]
                row.switch.invoke()
                self.assertFalse(win.compressed(102))
                self.assertEqual(settings["transport"], "auto")
                win.viewers = {d: ("alice", "bob") for d in app.DISPLAYS}
                with mock.patch.object(win, "media_label", side_effect=lambda d: "VNC · Raw" if d == 102 else ""):
                    win.render()
                    root.update()
                    self.assertTrue(row.route.winfo_ismapped())
                    self.assertEqual(row.route.cget("text"), "VNC · Raw")
                    self.assertIn("alice, bob", row.viewers.cget("text"))
                win.render()
                root.update()
                self.assertFalse(row.route.winfo_ismapped())
                self.assertFalse(errors)
            finally:
                root.destroy()
