"""Exercise the actual Tk widgets without SSH connections or viewers."""
import os
import sys
import tempfile
import threading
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
        for timer in self.win.timers.values():
            self.root.after_cancel(timer)
        self.assertFalse(self.errors)

    def test_tailnet_select_once_on_worker_and_restore(self):
        import time

        win, app = self.win, self.app
        ip = "100.72.6.10"
        seen = []

        def devices():
            seen.append(threading.current_thread())
            return app.tailnet.Status("Running", (app.tailnet.Device(ip, "studio.team.ts.net", "studio"),))

        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)

        with (mock.patch.object(app.tailnet, "status", side_effect=devices),
              mock.patch.object(app.SERVER, "tailscale_host", ""), mock.patch.object(win, "_reconnect")):
            self.settings["server"] = {"host": "example", "password": "protected"}
            win.tail_button.invoke()
            dialog = next(x for x in self.root.winfo_children()
                          if isinstance(x, app.tk.Toplevel) and x.title() == "Tailscale")
            combo = next(x for x in children(dialog) if isinstance(x, app.ttk.Combobox))
            end = time.monotonic() + 2
            while not combo.cget("values") and time.monotonic() < end:
                self.root.update()
                time.sleep(.01)
            self.assertEqual(len(seen), 1)
            self.assertIsNot(seen[0], threading.current_thread())
            self.assertIn(ip, combo.cget("values")[1])
            combo.current(1)
            save = next(x for x in children(dialog) if isinstance(x, app.ttk.Button) and x.cget("text") == "Save")
            save.invoke()
            self.assertEqual(app.SERVER.tailscale_host, ip)
            self.assertEqual(app.Settings(self.settings.path)["server"]["tailscale_host"], ip)
            self.assertEqual(self.settings["server"]["password"], "protected")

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


    def test_rustdesk_checkbox_routes_ssh_and_saves_the_choice(self):
        win, app = self.win, self.app
        with mock.patch.object(app.SERVER, "rustdesk_id", "test-peer"), mock.patch.object(win, "_reconnect"):
            win.render()
            self.root.update()
            self.assertTrue(win.rustdesk_option.winfo_ismapped())
            self.assertTrue(win.route.use_rustdesk)
            self.assertIn("SSH", win.transport_note.cget("text"))
            win.rustdesk_option.invoke()
            self.assertFalse(app.Settings(self.settings.path)["use_rustdesk"])
            self.assertFalse(win.route.use_rustdesk)
            self.assertIn("UDP", win.transport_note.cget("text"))
            win.rustdesk_option.invoke()
            self.assertTrue(win.route.use_rustdesk)

    def test_update_does_not_move_or_refit_the_display_table(self):
        win, root = self.win, self.root
        def layout():
            root.update()
            return (root.geometry(), win.table_canvas.winfo_height(),
                    win.rows[103].screen.winfo_rooty(), win.programs_button.winfo_rootx())

        before = layout()
        with mock.patch.object(self.app.updater.UpdateJob, "run"), mock.patch.object(win, "_fit") as fit:
            win.update_button.invoke()
            self.assertEqual(layout(), before)
            self.assertTrue(win.cancel_button.winfo_ismapped())
            self.assertTrue(win.update_bar.winfo_ismapped())
            win._show_progress("Downloading", 20, 100)
            self.assertEqual(layout(), before)
            with mock.patch.object(win.update_status, "configure") as draw:
                win._show_progress("Downloading", 20, 100)
                draw.assert_not_called()
            win.cancel_button.invoke()
            self.assertEqual(layout(), before)
            self.assertFalse(win.update_panel.winfo_ismapped())
            self.assertFalse(win.updating)
            fit.assert_not_called()

    def test_unchanged_status_does_not_repaint(self):
        win = self.win
        with mock.patch.object(win.rows[103].text, "configure") as draw, mock.patch.object(win, "_fit") as fit:
            for i in range(10):
                win.render()
            draw.assert_not_called()
            fit.assert_not_called()
            win.status[103] = self.app.Status(self.app.FAILED, detail="Check the address")
            win.render()
            draw.assert_called_once()

    def test_periodic_port_scan_is_async_and_discards_stale_results(self):
        win = self.win
        paused, proceed = threading.Event(), threading.Event()

        def scan(ports):
            paused.set()
            proceed.wait(3)
            return {self.app.port_for(103): 100}

        with mock.patch.object(self.app.system, "listening_ports", side_effect=scan) as listening:
            win._poll_ports()
            try:
                self.assertTrue(paused.wait(2))
                self.assertTrue(win.port_scan.is_alive())
                win._poll_ports()
                self.assertEqual(listening.call_count, 1)
                win.port_generation += 1
            finally:
                proceed.set()
                win.port_scan.join(2)
            win._pump()
            self.assertNotIn(103, win.foreign)
