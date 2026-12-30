"""Opt in only on a disposable X server. This test injects real X11 input."""
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


@unittest.skipUnless(os.environ.get("VTM_TEST_MPX") == "1", "requires isolated X server")
class MultiPointer(unittest.TestCase):
    def open(self, label):
        from pointer_session import command
        from video_window import find_screen_script
        # Run the same POSIX shell command sent over SSH, on this isolated display.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        Path(home.name, ".Xauthority").symlink_to(os.environ["XAUTHORITY"])
        disp = int(os.environ["DISPLAY"].lstrip(":").split(".")[0])
        prefix = find_screen_script(disp, 64567, pointer=True)
        _, key, user = label.split("-", 2) if label != "-" else ("", "000000000000", "observer")
        script = command(prefix, user, key, label == "-")
        proc = subprocess.Popen(["sh", "-c", script], env=dict(os.environ, HOME=home.name),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.close, proc)
        proc.reports = queue.Queue()

        def read():
            for line in proc.stdout:
                if line.startswith("VTM:peers "):
                    proc.reports.put(json.loads(line.split(" ", 1)[1]))
            proc.reports.put(None)

        threading.Thread(target=read, daemon=True).start()
        return proc

    @staticmethod
    def close(proc):
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdout.close()

    def expect(self, proc, expected):
        last = None
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            try:
                rows = proc.reports.get(timeout=0.25)
            except queue.Empty:
                continue
            self.assertIsNotNone(rows, "X11 helper exited early")
            last = {key: (name, x, y, mask) for key, name, x, y, mask in rows}
            if last == expected:
                return
        self.assertEqual(last, expected)

    @staticmethod
    def move(proc, x, y, mask):
        print(x, y, mask, file=proc.stdin, flush=True)

    def receiver(self, x):
        """One legacy X11 application per window, each with a separate X connection."""
        code = """
import sys, tkinter as tk
root = tk.Tk()
root.overrideredirect(True)
root.geometry('300x300+' + sys.argv[1] + '+50')
root.bind('<ButtonPress-1>', lambda e: print('down', e.x_root, e.y_root))
root.bind('<B1-Motion>', lambda e: print('drag', e.x_root, e.y_root))
root.bind('<ButtonRelease-1>', lambda e: print('up', e.x_root, e.y_root))
root.bind('<KeyPress>', lambda e: print('key', e.keysym, e.state & 5))
root.bind('<KeyRelease>', lambda e: print('release', e.keysym))
root.focus_set()
root.update()
print('ready')
root.mainloop()
"""
        proc = subprocess.Popen([sys.executable, "-u", "-c", code, str(x)],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, 2)
        self.addCleanup(proc.terminate)
        events = queue.Queue()
        def read():
            for line in proc.stdout:
                events.put(line.strip())

        threading.Thread(target=read, daemon=True).start()
        self.assertEqual(events.get(timeout=4), "ready")
        return events

    def test_two_applications_receive_clicks_and_drags(self):
        left, right = self.receiver(0), self.receiver(400)
        one = self.open("VTM-111111111111-alice")
        two = self.open("VTM-222222222222-alice")
        self.move(one, 100, 110, 1)
        self.move(two, 500, 140, 1)
        self.assertEqual(left.get(timeout=4), "down 100 110")
        self.assertEqual(right.get(timeout=4), "down 500 140")
        self.move(one, 110, 130, 1)
        self.move(two, 530, 150, 1)
        self.assertEqual(left.get(timeout=4), "drag 110 130")
        self.assertEqual(right.get(timeout=4), "drag 530 150")
        self.move(one, 110, 130, 0)
        self.move(two, 530, 150, 0)
        for events, expected in ((left, "up 110 130"), (right, "up 530 150")):
            event = events.get(timeout=4)
            while event.startswith("drag "):
                event = events.get(timeout=4)
            self.assertEqual(event, expected)
        self.expect(one, {"111111111111": ("alice", 110, 130, 0),
                          "222222222222": ("alice", 530, 150, 0)})

    def test_each_keyboard_keeps_its_clicked_window_when_pointers_cross(self):
        left, right = self.receiver(0), self.receiver(400)
        one, two = self.open("VTM-444444444444-alice"), self.open("VTM-555555555555-bob")
        for remote, events, x in ((one, left, 100), (two, right, 500)):
            self.move(remote, x, 120, 1)
            self.move(remote, x, 120, 0)
            self.assertEqual(events.get(timeout=4), f"down {x} 120")
            self.assertEqual(events.get(timeout=4), f"up {x} 120")
        self.move(one, 500, 140, 0)
        self.move(two, 100, 140, 0)
        print("k 1 65507", file=one.stdin, flush=True)  # Hold Ctrl while the other user types.
        self.assertEqual(left.get(timeout=4), "key Control_L 0")
        print("t 98", file=two.stdin, flush=True)
        self.assertEqual(right.get(timeout=4), "key b 0")
        self.assertEqual(right.get(timeout=4), "release b")
        print("k 1 99\nk 0 99\nk 0 65507", file=one.stdin, flush=True)
        self.assertEqual(left.get(timeout=4), "key c 4")
        self.assertEqual(left.get(timeout=4), "release c")
        self.assertEqual(left.get(timeout=4), "release Control_L")
        print("t 65", file=one.stdin, flush=True)
        self.assertEqual(left.get(timeout=4), "key Shift_L 0")
        self.assertEqual(left.get(timeout=4), "key A 1")
        self.assertEqual(left.get(timeout=4), "release A")
        self.assertEqual(left.get(timeout=4), "release Shift_L")

    def test_disconnect_releases_held_button(self):
        events = self.receiver(0)
        one = self.open("VTM-333333333333-bob")
        self.move(one, 100, 110, 1)
        self.assertEqual(events.get(timeout=4), "down 100 110")
        self.close(one)
        self.assertEqual(events.get(timeout=4), "up 100 110")

    def test_simultaneous_drag_and_disconnect(self):
        def core():
            return subprocess.check_output(["xdotool", "getmouselocation", "--shell"])

        before = core()
        a, b = "0123456789ab", "fedcba987654"
        observer = self.open("-")
        self.expect(observer, {})
        one, two = self.open("VTM-" + a + "-alice"), self.open("VTM-" + b + "-bob")
        self.move(one, 130, 120, 1)
        self.move(two, 720, 340, 1)
        expected = {a: ("alice", 130, 120, 1), b: ("bob", 720, 340, 1)}
        for client in (one, two, observer):
            self.expect(client, expected)
        self.move(one, 210, 170, 1)
        self.expect(observer, {a: ("alice", 210, 170, 1), b: expected[b]})
        self.move(two, 708, 293, 1)
        self.move(one, 210, 170, 0)
        self.expect(observer, {a: ("alice", 210, 170, 0), b: ("bob", 708, 293, 1)})
        self.assertEqual(core(), before)
        self.close(two)  # Disconnect in the middle of a drag.
        self.expect(one, {a: ("alice", 210, 170, 0)})
        self.close(one)
        self.expect(observer, {})
        self.assertEqual(core(), before)
        self.assertNotIn(b"VTM-", subprocess.check_output(["xinput", "list", "--short"]))
