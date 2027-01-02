"""Opt in only on a disposable X server. This test injects real X11 input."""
import json
import os
import queue
import socket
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

    def shared(self):
        # Only the disposable CI server has this private, local RFB socket.
        from video_window import RfbInput
        client = RfbInput.__new__(RfbInput)
        client.sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(client.close)
        client.sock.settimeout(4)
        client.sock.connect(os.environ["VTM_TEST_VNC_SOCKET"])
        client.levels = None
        client.handshake()
        return client

    @staticmethod
    def tap(proc, x, y):
        # The SSH pipe can deliver both transitions in a single read.
        print(f"{x} {y} 1\n{x} {y} 0", file=proc.stdin, flush=True)

    @unittest.skipUnless(os.environ.get("VTM_TEST_VNC_SOCKET"), "needs the disposable RFB server")
    def test_regular_vnc_and_two_independent_users(self):
        left, middle, right = self.receiver(0), self.receiver(350), self.receiver(700)
        shared = self.shared()
        a, b = self.open("VTM-123456789abc-alice"), self.open("VTM-abc123456789-bob")
        self.move(a, 100, 110, 0)
        self.move(b, 500, 110, 0)
        self.expect(a, {"123456789abc": ("alice", 100, 110, 0), "abc123456789": ("bob", 500, 110, 0)})
        for y in range(100, 125):
            self.tap(a, 100, y)
            self.tap(b, 500, y)
            shared.pointer(800, y, 1)
            shared.pointer(800, y, 0)
        for events, x in [(left, 100), (middle, 500), (right, 800)]:
            for y in range(100, 125):
                self.assertEqual(events.get(timeout=4), f"down {x} {y}")
                self.assertEqual(events.get(timeout=4), f"up {x} {y}")
        self.move(a, 100, 125, 1)
        self.assertEqual(left.get(timeout=4), "down 100 125")
        shared.pointer(810, 150, 1)
        self.assertEqual(right.get(timeout=4), "down 810 150")
        self.close(a)
        self.assertEqual(left.get(timeout=4), "up 100 125")
        shared.pointer(830, 160, 1)
        self.assertEqual(right.get(timeout=4), "drag 830 160")
        shared.pointer(830, 160, 0)
        self.assertEqual(right.get(timeout=4), "up 830 160")
        self.tap(b, 540, 130)
        self.assertEqual(middle.get(timeout=4), "down 540 130")
        self.assertEqual(middle.get(timeout=4), "up 540 130")

    @unittest.skipUnless(os.environ.get("VTM_TEST_VNC_SOCKET"), "needs the disposable RFB server")
    def test_mixed_clicks_in_one_legacy_window_activate_both_buttons(self):
        # Raw X events can all arrive even when a toolkit silently ignores
        # a click. Count actual commands on two controls, not just events.
        import tkinter as tk
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.overrideredirect(True)
        root.geometry("300x300+0+50")
        hits = []
        for i in range(2):
            button = tk.Button(root, text=str(i), command=lambda i=i: hits.append(i))
            button.place(x=150 * i, y=0, width=150, height=300)
        root.update()

        def expect_hits(count):
            end = time.monotonic() + 3
            while len(hits) < count and time.monotonic() < end:
                root.update()
                time.sleep(.002)
            self.assertEqual(len(hits), count, hits)

        shared = self.shared()
        shared.pointer(200, 100, 1)
        shared.pointer(200, 100, 0)
        expect_hits(1)
        self.assertEqual(hits.pop(), 1)
        a = self.open("VTM-123456789abc-alice")
        self.move(a, 100, 120, 0)
        self.expect(a, {"123456789abc": ("alice", 100, 120, 0)})
        for i in range(10):
            self.tap(a, 100, 120)
            expect_hits(i * 2 + 1)
            shared.pointer(200, 100, 1)
            shared.pointer(200, 100, 0)
            expect_hits(i * 2 + 2)
        self.assertEqual(hits, [0, 1] * 10)
        hits.clear()
        # The two presses overlap. The original shared pointer must never
        # have to move away from its button to make another click work.
        self.move(a, 100, 120, 1)
        time.sleep(.01)
        shared.pointer(200, 100, 1)
        shared.pointer(200, 100, 0)
        time.sleep(.01)
        self.move(a, 100, 120, 0)
        expect_hits(2)
        self.assertCountEqual(hits, [0, 1])
        hits.clear()
        shared.pointer(200, 100, 1)
        time.sleep(.01)
        self.tap(a, 100, 120)
        time.sleep(.01)
        shared.pointer(200, 100, 0)
        expect_hits(2)
        self.assertCountEqual(hits, [0, 1])

        hits.clear()
        b = self.open("VTM-abc123456789-bob")
        self.move(b, 200, 120, 0)
        self.expect(b, {"123456789abc": ("alice", 100, 120, 0), "abc123456789": ("bob", 200, 120, 0)})
        for i in range(25):
            self.tap(a, 100, 120)
            self.tap(b, 200, 120)
            expect_hits(2 * i + 2)
        self.assertCountEqual(hits, [0, 1] * 25)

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
