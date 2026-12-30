"""The server's data: read once from a JSON file, checked, and then remembered."""
import json
import shutil
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from test_tunnel import ORIGINAL_TARGETS, app
from test_window import Window as WindowTest

GOOD = {"host": "server.example.com", "ssh_port": 2200, "users": ["anna", "bob"], "password": "sècret one",
        "rustdesk_id": "123456789", "rustdesk_password": "another"}
SERVER = app.Server("server.example.com", 2200, ("anna", "bob"), "sècret one", "123456789", "another")


class File(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.path = self.folder / "connection.json"

    def read(self, text, encoding="utf-8"):
        self.path.write_text(text if isinstance(text, str) else json.dumps(text), encoding=encoding)
        return app.Server.read(self.path)

    def test_good_files(self):
        self.assertEqual(self.read(GOOD), SERVER)
        self.assertEqual(self.read(json.dumps(GOOD, ensure_ascii=False), "utf-8-sig"), SERVER)     # Notepad
        self.assertEqual(self.read({**GOOD, "ssh_port": "2200", "rustdesk_id": 123456789, "host": " server.example.com "}),
                         SERVER)
        self.assertEqual(self.read({**GOOD, "rustdesk_id": "123 456 789"}), SERVER)
        without = self.read({key: value for key, value in GOOD.items() if not key.startswith("rustdesk")})
        self.assertEqual((without.rustdesk_id, without.rustdesk_password), ("", ""))

    def test_example_in_the_repository_is_valid(self):
        app.Server.read(Path(app.__file__).with_name("connection.example.json"))

    def test_targets_through_rustdesk(self):
        with mock.patch.object(app.Server, "targets", ORIGINAL_TARGETS):
            self.assertEqual(SERVER.targets(), (("127.0.0.1", 22), ("127.0.0.1", 2200), ("server.example.com", 2200)))

    def test_what_is_wrong_is_said(self):
        for change, named in (({"host": "-oProxyCommand=x"}, "host"), ({"host": "a b"}, "host"), ({"host": 3.5}, "host"),
                              ({"ssh_port": 0}, "ssh_port"), ({"ssh_port": 70000}, "ssh_port"),
                              ({"ssh_port": None}, "ssh_port"), ({"users": []}, "users"), ({"users": "anna"}, "users"),
                              ({"users": ["anna", "-x"]}, "users"), ({"password": ""}, "password"),
                              ({"password": "a\nb"}, "password"), ({"rustdesk_id": "--x"}, "rustdesk_id"),
                              ({"rustdesk_password": ""}, "rustdesk_password")):
            with self.subTest(change), self.assertRaisesRegex(ValueError, f"missing or wrong: {named}[.]$"):
                self.read({**GOOD, **change})
        with self.assertRaisesRegex(ValueError, "wrong: ssh_port, users[.]"):
            self.read({"host": "a", "password": "b"})

    def test_other_files_are_refused(self):
        for text in ("[]", "3", "{}", '{"name": "something else"}'):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "not the file"):
                self.read(text)
        with self.assertRaisesRegex(ValueError, "mistake in line 2"):
            self.read('{"host": "a",\n "users": [}')
        self.path.write_bytes(b"\xff\xfe\x00\x81binary")
        with self.assertRaisesRegex(ValueError, "not the file"):
            app.Server.read(self.path)
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            app.Server.read(self.folder / "nothing.json")

    def test_remembered_with_the_passwords_encrypted(self):
        settings = app.Settings(self.folder / "settings.json")
        settings["server"] = SERVER.to_save()
        text = settings.path.read_text(encoding="utf-8")
        if "plain:" not in text:                    # on Linux, where there is no keyring
            self.assertNotIn("cret one", text)
            self.assertNotIn("another", text)
        found = app.Server()
        self.assertTrue(found.recall(app.Settings(settings.path)["server"]))
        self.assertEqual(found, SERVER)

    def test_damaged_memory_counts_as_missing(self):
        saved = SERVER.to_save()
        for damaged in ({}, {**saved, "password": "not base64!"}, {**saved, "host": ""}, {"host": "a"}, {**saved, "users": 3}):
            found = app.Server()
            self.assertFalse(found.recall(damaged), damaged)
            self.assertEqual(found, app.Server())


class FirstStart(WindowTest):
    """The window of a program that does not know the server yet."""

    def setUp(self):
        super().setUp()
        self.good = {"host": "127.0.0.1", "ssh_port": self.server.port, "users": ["tester", "dalton"],
                     "password": "not-a-secret"}
        self.file = Path(self.home) / "given.json"
        self.file.write_text(json.dumps(self.good))
        self.restart(app.Server())

    def restart(self, server, beside=None):
        """The program again, knowing only what is in its settings and in the file beside it."""
        self.window.quit()
        before = app.Server(**vars(app.SERVER))
        self.addCleanup(app.SERVER.take, before)
        app.SERVER.take(server)
        self.root = tk.Tk()
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        with mock.patch.object(app, "CONNECTION_FILE", beside or app.CONNECTION_FILE):
            self.window = app.TunnelManagerApp(self.root, app.Settings(self.settings.path))

    def choose(self, path):
        with mock.patch.object(app.filedialog, "askopenfilename", return_value=str(path)):
            self.window.setup.main.invoke()

    def test_the_file_is_asked_once_and_remembered(self):
        self.until(lambda: self.window.setup)
        setup = self.window.setup
        self.assertEqual(setup.headline.cget("text"), "Which server?")
        self.assertIn("missing", self.window.address.cget("text"))
        self.choose("")                                     # closed without choosing
        self.assertEqual(app.SERVER.host, "")
        wrong = Path(self.home) / "wrong.json"
        wrong.write_text("{}")
        with mock.patch.object(app.messagebox, "showerror") as error:
            self.choose(wrong)
        self.assertIn("not the file", error.call_args[0][1])
        self.assertEqual((app.SERVER.host, setup.headline.cget("text")), ("", "Which server?"))

        self.choose(self.file)
        self.assertEqual(setup.headline.cget("text"), "Everything is in place")
        self.assertIn("Remembered", setup.server_state.cget("text"))
        setup.close()
        self.file.unlink()                                  # it is no longer needed
        self.window.rows[102].tunnel.invoke()
        self.until(lambda: self.window.status[102].state == app.OPEN)
        self.assertNotIn("not-a-secret", "\n".join(self.window.log_lines))

        with mock.patch.object(app.messagebox, "askokcancel", return_value=True):
            self.restart(app.Server())
        self.assertEqual((app.SERVER.host, app.SERVER.password), ("127.0.0.1", "not-a-secret"))
        self.assertIn(f"on 127.0.0.1, port {self.server.port}", self.window.address.cget("text"))
        self.root.after(400, lambda: setattr(self, "waited", True))
        self.until(lambda: getattr(self, "waited", False))
        self.assertIsNone(self.window.setup)

    def test_opening_a_display_without_the_data_asks_for_them(self):
        self.until(lambda: self.window.setup)
        self.window.setup.close()
        self.window.rows[102].screen.invoke()
        self.root.update()
        self.assertTrue(self.window.setup.winfo_exists())
        self.assertEqual(self.window.status[102].state, app.CLOSED)
        self.window.setup.close()

    def test_file_next_to_the_program_is_taken_by_itself(self):
        self.restart(app.Server(), beside=self.file)
        self.assertEqual(app.SERVER.host, "127.0.0.1")
        self.assertTrue(self.window.settings["server"])
        self.file.write_text(json.dumps({**self.good, "host": "other.example.com"}))     # known already: not looked at
        self.restart(app.Server(), beside=self.file)
        self.assertEqual(app.SERVER.host, "127.0.0.1")

    def test_damaged_file_next_to_the_program_opens_the_question(self):
        self.file.write_text("{")
        self.restart(app.Server(), beside=self.file)
        self.assertIn("damaged", "\n".join(self.window.log_lines))
        self.until(lambda: self.window.setup)
        self.window.setup.close()

    def test_another_file_closes_the_tunnels_to_the_old_server(self):
        self.restart(app.Server(), beside=self.file)
        self.window.rows[103].tunnel.invoke()
        self.until(lambda: self.window.status[103].state == app.OPEN)
        self.window.use_server(app.Server.read(self.file))              # the same data: nothing changes
        self.assertEqual(self.window.status[103].state, app.OPEN)
        self.file.write_text(json.dumps({**self.good, "ssh_port": 1, "users": ["dalton"]}))
        self.window.use_server(app.Server.read(self.file))
        self.until(lambda: self.window.status[103].state == app.CLOSED)
        self.assertEqual((app.SERVER.ssh_port, self.window.settings.user()), (1, ""))


# Only the tests written here, not again those of the class they start from.
for name in dir(WindowTest):
    if name.startswith("test_"):
        setattr(FirstStart, name, None)
del WindowTest

if __name__ == "__main__":
    unittest.main(verbosity=2)
