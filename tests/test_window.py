"""Tests of the window: the user's clicks, against fake servers on 127.0.0.1."""
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from desktop import WINDOWS, corner, moved
from test_tunnel import PLINK, VIEWER, FakeSSHServer, FakeVncServer, app, collect, free_port, tearDownModule  # noqa: F401


def video_command(options):
    """The other process has to use the made-up credentials of the tests too."""
    return [sys.executable, "-B", str(Path(__file__).with_name("test_video.py")), "--video", json.dumps(options)]


@unittest.skipUnless(PLINK and VIEWER, "plink and TightVNC Viewer are needed")
class Window(unittest.TestCase):
    COMPRESSION = False

    def setUp(self):
        collect()
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        for folder in ("AppData/Local", "AppData/Roaming", "Desktop"):
            os.makedirs(os.path.join(self.home, folder))
        self.vnc = FakeVncServer(password=app.SERVER.password[:8]).start()
        self.addCleanup(self.vnc.stop)
        self.ports = {d: free_port() for d in app.DISPLAYS}
        self.server = FakeSSHServer(forward_map={p: self.vnc.port for p in self.ports.values()}).start()
        self.addCleanup(self.server.stop)
        for patch in (mock.patch.object(app.TunnelManagerApp, "_refresh_viewers"),
                      mock.patch.object(app.TunnelManagerApp, "check_updates"),
                      mock.patch.multiple(app, port_for=self.ports.get, video_command=video_command),
                      mock.patch.object(app.SERVER, "ssh_port", self.server.port),
                      mock.patch.dict(os.environ, {"USERPROFILE": self.home})):
            patch.start()
            self.addCleanup(patch.stop)

        self.settings = app.Settings(Path(self.home) / "settings.json")
        self.settings["host_keys"] = {app.host_id(): self.server.fingerprint}
        self.settings["user"] = "tester"
        # Compression is in test_video.py.
        self.settings["compression"] = {str(d): self.COMPRESSION for d in app.DISPLAYS}
        self.root = tk.Tk()
        self.errors = []
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        self.window = app.TunnelManagerApp(self.root, self.settings)
        self.addCleanup(self.close)

    def close(self):
        for screen in self.window.screens.values():
            screen.proc.kill()
            screen.proc.wait()
        if not self.window.closing:
            self.window.status = {d: app.Status(app.CLOSED) for d in app.DISPLAYS}
            self.window.quit()
        self.assertEqual(self.errors, [])

    def until(self, condition, timeout=12):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.root.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail(f"it did not happen: {[(d, s) for d, s in self.window.status.items()]}\n"
                  + "\n".join(self.window.log_lines))

    def states(self):
        return [s.state for s in self.window.status.values()]

    def test_one_click_opens_tunnel_and_screen(self):
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready")
        first = self.window._screen(102)
        self.assertIsNotNone(first)
        self.window.rows[102].screen.invoke()         # already open: it comes to the front, no other opens
        self.until(lambda: self.window.screens[102] is first)

    def test_impatient_double_click_opens_one_screen(self):
        self.window.rows[102].tunnel.invoke()
        self.until(lambda: self.states()[0] == app.OPEN)
        self.window.rows[102].screen.invoke()
        first = self.window.screens[102]
        self.window.rows[102].screen.invoke()
        self.assertIs(self.window.screens[102], first)

    def test_screen_comes_back_after_a_drop(self):
        self.settings["auto_reconnect"] = True
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready")
        first = self.window.screens[102].proc
        self.server.drop_all("fin")
        self.until(lambda: self.states()[0] == app.WAITING)
        self.assertNotIn("Screen open", self.window.describe(102)[1])
        self.until(lambda: len(self.vnc.clients) > 1 and self.vnc.clients[1].state == "ready")
        self.assertIsNotNone(first.wait(2))
        self.assertIsNotNone(self.window._screen(102))

    def test_new_speed_applies_to_open_screens_in_the_same_place(self):
        self.settings["profile"] = "slow"
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready")
        first = self.window.screens[102].proc
        self.until(lambda: app.system.window_place(first.pid))
        kind, place = app.system.window_place(first.pid)
        place = moved(place, 83)
        self.assertTrue(app.system.set_window_place(first.pid, kind, place))
        for key in ("fast", "normal"):              # a change of mind opens only the last one
            self.window.speed_buttons[key].invoke()
        self.until(lambda: len(self.vnc.clients) > 1 and self.vnc.clients[1].state == "ready")
        self.assertIsNotNone(first.wait(2))
        screen = self.window.screens[102]
        if WINDOWS:
            self.assertIn("-encoding=tight", screen.proc.args)
            self.assertIn("-compressionlevel=6", screen.proc.args)
        else:
            self.assertTrue({6 - 256, 6 - 32} <= set(self.vnc.clients[1].encodings))
        self.assertEqual(app.Settings(self.settings.path)["profile"], "normal")
        self.until(lambda: not screen.place)
        self.assertEqual(corner(app.system.window_place(screen.proc.pid)[1]), corner(place))
        self.assertEqual(self.states()[0], app.OPEN)

    def test_speed_changes_only_with_a_click(self):
        self.root.update()
        for button in self.window.speed_buttons.values():
            button.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertEqual((self.window.speed_var.get(), self.settings["profile"]), ("slow", "slow"))

    def test_closing_the_tunnel_closes_its_screen(self):
        self.window.rows[102].screen.invoke()
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready")
        proc = self.window.screens[102].proc
        self.window.rows[102].tunnel.invoke()
        self.assertIsNotNone(proc.wait(2))

    def test_button_says_close_tunnel_while_connecting_too(self):
        for state in (app.CONNECTING, app.OPEN, app.WAITING):
            self.window.status[102] = app.Status(state)
            self.assertEqual(self.window.describe(102)[2], "Close tunnel")
        self.window.status[102] = app.Status(app.CLOSED)

    def test_unticking_reconnect_stops_the_countdown(self):
        self.settings["auto_reconnect"] = True
        self.window.rows[102].tunnel.invoke()
        self.until(lambda: self.states()[0] == app.OPEN)
        self.server.drop_all("fin")
        self.until(lambda: self.states()[0] == app.WAITING)
        self.window.auto_var.set(False)
        self.window._auto_reconnect_changed()
        self.assertEqual(self.states()[0], app.FAILED)
        self.until(lambda: not self.window.sessions[102].alive())
        self.assertEqual(self.server.count("auth-ok"), 1)

    def test_log_opens_in_a_resized_window(self):
        root = self.root
        root.update()
        root.geometry(f"{root.winfo_width() + 60}x{root.winfo_height() + 1}")
        root.update()
        before = root.winfo_height()
        self.window.log_button.invoke()
        root.update()
        self.assertGreater(self.window.log_text.winfo_height(), 80)
        self.window.log_button.invoke()
        root.update()
        self.assertFalse(self.window.log_frame.winfo_ismapped())
        self.assertEqual(root.winfo_height(), before)

    def test_long_names_and_messages_keep_the_buttons_visible(self):
        root = self.root
        root.update()
        root.geometry(f"{root.winfo_width()}x{root.winfo_height()}")      # as after the user resized it
        self.settings["names"] = {str(d): "W" * 30 for d in app.DISPLAYS}
        for d in app.DISPLAYS:
            self.window.status[d] = app.Status(app.FAILED, detail="A long message that wraps around. " * 4)
        self.window.render()
        for _ in range(5):
            root.update()
            time.sleep(0.05)
        for widget in (self.window.rows[102].more, self.window.log_button):
            self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                 root.winfo_rootx() + root.winfo_width())
            self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                 root.winfo_rooty() + root.winfo_height())

    def test_port_used_by_another_program_is_explained(self):
        with socket.create_server(("127.0.0.1", self.ports[105])):
            self.window._rescan()
            _, text, _, enabled, error = self.window.describe(105)
            self.assertTrue(error and not enabled and "Open screen works" in text)
            with mock.patch.object(app.system, "process_path", return_value=os.path.join("x", "putty.exe")):
                self.assertEqual(self.window.describe(105)[1], "Tunnel already open with putty.exe.")

    def test_start_all_and_stop_all(self):
        self.window.start_all_button.invoke()
        self.until(lambda: self.states() == [app.OPEN] * len(app.DISPLAYS))
        self.window.stop_all_button.invoke()
        self.assertEqual(self.states(), [app.CLOSED] * len(app.DISPLAYS))
        self.until(lambda: not any(s.alive() for s in self.window.sessions.values()))
        self.assertFalse(set(self.ports.values()) & set(app.system.listening_ports()))

    def test_start_all_stops_at_the_first_refused_password(self):
        self.server.password = "another one"
        with mock.patch.object(app.simpledialog, "askstring", return_value=None) as ask:
            self.window.start_all_button.invoke()
            self.until(lambda: app.FAILED in self.states())
            self.until(lambda: not self.window.start_queue)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(self.states(), [app.FAILED] + [app.CLOSED] * (len(app.DISPLAYS) - 1))
        self.assertEqual(self.server.count("auth-ok"), 0)

    def restart(self):
        """Close the window and open another with the settings saved on disk."""
        with mock.patch.object(app.messagebox, "askokcancel", return_value=True):   # a tunnel may be open
            self.window.quit()
        self.assertEqual(self.errors, [])
        self.settings = app.Settings(self.settings.path)
        self.root = tk.Tk()
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        self.window = app.TunnelManagerApp(self.root, self.settings)
        self.root.update()

    def answer(self, name, adding=False):
        """Fill in the question about the user name as soon as it appears."""
        asked = []

        def fill():
            dialog = next((w for w in self.root.winfo_children() if isinstance(w, app.UserWindow)), None)
            if not dialog:
                self.root.after(20, fill)
                return
            asked.append(dialog.choice.get())
            if name is None:
                dialog.destroy()
            elif name in self.settings.users():
                dialog.choice.set(name)
                dialog.go_on.invoke()
            else:
                dialog.entry.focus_force()
                for bad in ("", "a b", "-x", "me@home"):
                    dialog.choice.set(dialog.ANOTHER)
                    dialog.entry.delete(0, "end")
                    dialog.entry.insert(0, bad)
                    dialog.go_on.invoke()
                    self.assertTrue(dialog.winfo_exists() and dialog.error.cget("text"))
                dialog.entry.delete(0, "end")
                dialog.entry.insert(0, name)
                dialog.go_on.invoke()
        self.root.after(20, fill)
        return asked

    def test_first_connection_asks_for_the_user_name(self):
        self.settings["user"] = ""
        asked = self.answer(None)                   # giving up connects nothing
        self.window.rows[102].screen.invoke()
        self.assertEqual((self.states()[0], self.window.open_next, asked), (app.CLOSED, {}, ["tester"]))
        self.server.user = "dalton"
        self.answer("dalton")
        self.window.start_all_button.invoke()
        self.until(lambda: self.states() == [app.OPEN] * len(app.DISPLAYS))
        self.assertEqual(self.window.user_button.cget("text"), "dalton")
        self.restart()
        self.assertEqual((self.settings.user(), self.window.user_button.cget("text")), ("dalton", "dalton"))

    def test_new_user_name_is_remembered_and_can_be_removed(self):
        self.answer("anna.b")
        self.assertTrue(self.window.ask_user(adding=True))
        self.restart()
        self.window._fill_user_menu()
        menu = self.window.user_menu
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) != "separator"]
        self.assertEqual(labels, ["tester", "dalton", "anna.b", "Add another…", "Password of anna.b…",
                                  "Remove anna.b"])
        self.window.remove_user("anna.b")
        self.assertEqual((self.settings.user(), self.settings.users()), ("tester", ["tester", "dalton"]))

    def test_changing_user_reconnects_and_brings_the_screens_back(self):
        self.window.rows[102].screen.invoke()
        self.window.open_tunnel(103)
        self.until(lambda: self.vnc.clients and self.vnc.clients[0].state == "ready"
                   and self.states()[1] == app.OPEN)
        self.server.user = "dalton"
        self.window.use_user("dalton")
        self.until(lambda: self.states()[:2] == [app.OPEN] * 2 and len(self.vnc.clients) > 1
                   and self.vnc.clients[1].state == "ready", timeout=20)
        self.assertEqual(self.states()[2:], [app.CLOSED] * (len(app.DISPLAYS) - 2))
        self.assertIsNotNone(self.window._screen(102))
        self.assertEqual(self.server.count("auth-ok"), 4)

    def test_user_with_another_password_is_asked_for_it_once(self):
        self.server.user, self.server.password = "dalton", "of dalton"
        self.window.use_user("dalton")
        with mock.patch.object(app.simpledialog, "askstring", return_value="of dalton") as ask:
            self.window.start_all_button.invoke()
            self.until(lambda: self.states() == [app.OPEN] * len(app.DISPLAYS))
        self.assertEqual(ask.call_count, 1)
        self.assertNotIn("of dalton", "\n".join(self.window.log_lines))        # the file: see test_tunnel.py
        self.window.stop_all_button.invoke()
        self.restart()
        self.window.open_tunnel(104)
        self.until(lambda: self.states()[2] == app.OPEN)

    def test_choices_and_window_come_back_after_a_restart(self):
        root, window = self.root, self.window
        root.update()
        window.speed_buttons["fast"].invoke()
        window.rows[103].video_menu.invoke(list(app.VIDEO_MODES).index("auto"))
        window.fit_var.set(False)
        window._save("fit", False)
        window.log_button.invoke()
        root.update()
        root.geometry(f"{root.winfo_width() + 70}x{root.winfo_height() + 40}+150+90")
        root.update()
        place = root.geometry()
        self.restart()
        self.assertEqual(self.root.geometry(), place)
        self.assertEqual((self.window.speed_var.get(), self.window.fit_var.get(), self.window.log_open),
                         ("fast", False, True))
        self.assertEqual([self.window.compressed(d) for d in self.window.rows],
                         [self.window.rows[103] is row for row in self.window.rows.values()])
        self.window.log_button.invoke()
        self.root.update()
        self.assertLess(self.root.winfo_height(), int(place.split("x")[1].split("+")[0]) - 100)

    def test_place_on_a_monitor_that_is_gone_is_ignored(self):
        self.root.update()
        self.window.quit()
        self.settings["window"] = {"place": "+31000+29000", "size": "x", "log": "yes", "zoomed": 1}
        self.root = tk.Tk()
        self.window = app.TunnelManagerApp(self.root, self.settings)
        self.root.update()
        self.assertLess(self.root.winfo_x(), 30000)
        self.assertFalse(self.window.log_open)

    def test_first_connection_asks_for_the_fingerprint_once(self):
        self.settings["host_keys"] = {}
        with mock.patch.object(app.messagebox, "askyesno", return_value=True) as ask:
            self.window.start_all_button.invoke()
            self.until(lambda: self.states() == [app.OPEN] * len(app.DISPLAYS))
        self.assertEqual(ask.call_count, 1)
        self.assertIn(self.server.fingerprint, ask.call_args.args[1])
        self.assertEqual(app.Settings(self.settings.path)["host_keys"],
                         {app.host_id(): self.server.fingerprint})

    def test_refusing_the_fingerprint_connects_nothing(self):
        self.settings["host_keys"] = {}
        with mock.patch.object(app.messagebox, "askyesno", return_value=False):
            self.window.rows[102].screen.invoke()
            self.until(lambda: self.states()[0] == app.FAILED and not self.window.open_next)
        self.assertEqual(self.server.count("auth-ok"), 0)
        self.assertEqual(self.settings["host_keys"], {})

    def test_tunnel_opened_elsewhere_can_be_used_and_closed(self):
        other = app.Session(103, PLINK, lambda: self.server.fingerprint, lambda: False,
                            lambda *_: None, app.system.ChildJob())
        other.start()
        self.addCleanup(other.stop)
        self.until(lambda: self.window.scan_ports() or 103 in self.window.foreign)
        self.assertIn("already open", self.window.describe(103)[1])
        with mock.patch.object(app.messagebox, "askokcancel", return_value=True):
            self.window.rows[103].tunnel.invoke()
        self.until(lambda: self.window.scan_ports() or 103 not in self.window.foreign)

    @unittest.skipIf(WINDOWS, "only for Linux")
    def test_setup_says_how_to_install_by_hand(self):
        self.window.open_setup()
        setup = self.window.setup
        self.assertEqual(list(setup.cards), ["plink", "rustdesk"])
        with mock.patch.object(app, "find_tool", return_value=""):
            setup.refresh()
        self.assertIn("putty-tools", setup.intro.cget("text"))
        self.assertEqual(setup.main.cget("text"), "Open the site")
        setup.refresh()
        self.assertEqual(setup.headline.cget("text"), "Everything is in place")
        setup.close()

    @unittest.skipUnless(WINDOWS, "only for Windows")
    def test_missing_program_opens_the_setup(self):
        find = app.find_tool
        with mock.patch.object(app, "find_tool", lambda t, s: "" if t is app.VIEWER else find(t, s)):
            self.window.rows[103].screen.invoke()
            self.root.update()
            setup = self.window.setup
            self.assertEqual(setup.headline.cget("text"), "Something is missing")
            self.assertEqual(setup.main.cget("text"), "Install what is missing")
            # The real installation is replaced: what matters here is what happens next.
            with mock.patch.object(app.system, "install_tool", return_value="installation cancelled."):
                setup.main.invoke()
                self.until(lambda: not setup.busy)
            self.assertIn("cancelled", setup.progress_text.cget("text"))
        with mock.patch.object(app, "rustdesk_source", return_value=""), \
                mock.patch.object(app.SERVER, "rustdesk_id", "1"):
            self.assertEqual(app.missing_tools(self.settings), [app.RUSTDESK])
            setup.refresh()
            self.assertIn("Missing", setup.cards["rustdesk.exe"][0].cget("text"))
        setup.refresh()
        self.assertIn(f"Version {app.RUSTDESK_VERSION}, included", setup.cards["rustdesk.exe"][0].cget("text"))
        self.assertEqual(setup.progress_text.cget("text"), "")
        self.assertEqual(setup.headline.cget("text"), "Everything is in place")
        setup.close()

    def test_quit_asks_only_when_something_is_open(self):
        self.window.rows[104].tunnel.invoke()
        self.until(lambda: self.window.status[104].state == app.OPEN)
        with mock.patch.object(app.messagebox, "askokcancel", return_value=False) as ask:
            self.window.quit()
            self.assertEqual(ask.call_count, 1)
            self.assertFalse(self.window.closing)
            ask.return_value = True
            self.window.quit()
        self.assertNotIn(self.ports[104], app.system.listening_ports())


if __name__ == "__main__":
    unittest.main(verbosity=2)
