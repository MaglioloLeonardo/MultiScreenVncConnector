"""Opt-in integration test on a throwaway Linux host provisioned by server/install.sh."""
import os
import queue
import subprocess
import time
import unittest
from pathlib import Path


class LocalRemote:
    """Use exactly the server argv and stdin a verified plink session would see."""

    def __init__(self, script, user):
        import pwd
        cmd = ["sh", "-c", script]
        if user != pwd.getpwuid(os.getuid()).pw_name:
            assert user == "vtmguest" and os.environ.get("VTM_TEST_GUEST") == "1"
            cmd[:0] = ["sudo", "-n", "-u", "vtmguest", "--"]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        self.stdin = self.proc.stdin
        self.stdout = self.proc.stdout

    def messages(self):
        for line in self.proc.stderr:
            # Never include configuration, SSH material or clipboard contents in logs.
            if line.startswith((b"OSError", b"RuntimeError", b"NameError", b"PermissionError")):
                print("Helper failed:", line.split(b":", 1)[0].decode())
        return ()

    def close(self):
        try:
            self.stdin.close()
            self.proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()
        finally:
            self.stdout.close()
            self.proc.stderr.close()


@unittest.skipUnless(os.environ.get("VTM_TEST_WOLF") == "1", "requires a disposable Wolf instance")
class Desktop(unittest.TestCase):
    def test_receive_and_control_real_desktop(self):
        # Exercise the actual manager IDs against the short X11 numbers, even
        # when both authority files and the SSH user are shared.
        mapped = os.environ.get("VTM_TEST_MAPPED") == "1"
        for number in range(102, 106) if mapped else (102,):
            with self.subTest(screen=number):
                self.exercise(number, number - 100 if mapped else number)

    def exercise(self, number, actual):
        import pwd
        import tkinter as tk
        import wolf_stream as wolf
        from video_window import VideoOptions
        import presence

        user = pwd.getpwuid(os.getuid()).pw_name
        vpn = os.environ.get("VTM_TEST_TAIL_IP", "")
        bridge = os.environ.get("VTM_TEST_BRIDGE_IP", "")
        os.environ.update(DISPLAY=f":{actual}", XAUTHORITY=f"/etc/vtm-wolf/users/{user}/Xauthority")
        root = tk.Tk(screenName=f":{actual}")
        self.addCleanup(root.destroy)
        root.overrideredirect(True)
        root.geometry("480x360+0+0")
        channel = (number - 102) % 3
        root.config(bg=("#ff0000", "#00ff00", "#0000ff")[channel])
        hits = []
        root.bind("<ButtonRelease-1>", lambda e: hits.append((e.x, e.y)))
        typed = []
        root.bind("<KeyPress>", lambda e: typed.append(e.keysym))
        root.update()
        root.focus_force()
        for independent in (False, True):
            with self.subTest(independent=independent):
                opt = VideoOptions(number, number + 5900, "", user=user, independent_pointers=independent,
                                   rustdesk=os.environ.get("VTM_TEST_RELAY") == "1",
                                   tailscale=bool(vpn), media_host=bridge or vpn, service_ip=vpn if bridge else "")
                events = queue.Queue()
                ctrl, stream, frame = wolf.open_wolf(opt, bridge or vpn or "127.0.0.1", LocalRemote,
                                                      lambda *msg: events.put(msg))
                try:
                    self.assertTrue(ctrl.ready)
                    self.assertEqual(getattr(stream, "relayed", False), opt.rustdesk)
                    self.assertGreaterEqual(frame.width, 480)
                    self.assertGreaterEqual(frame.height, 360)
                    plane = frame.reformat(format="rgb24").planes[0]
                    pixel = bytes(memoryview(plane)[120 * plane.line_size + 300:120 * plane.line_size + 303])
                    self.assertGreater(pixel[channel], 175, pixel)
                    self.assertLess(max(pixel[:channel] + pixel[channel+1:]), 70, pixel)
                    before = len(hits)
                    ctrl.send(100, 120, 1)
                    ctrl.send(100, 120, 0)
                    end = time.monotonic() + 3
                    while len(hits) == before and time.monotonic() < end:
                        root.update()
                        time.sleep(.005)
                    self.assertEqual(len(hits), before + 1)
                    self.assertEqual(hits[-1], (100, 120))
                    old = len(typed)
                    ctrl.send_key(True, ord("a"))
                    ctrl.send_key(False, ord("a"))
                    end = time.monotonic() + 2
                    while len(typed) == old and time.monotonic() < end:
                        root.update()
                        time.sleep(.005)
                    self.assertEqual(typed[old:], ["a"])
                    out = subprocess.check_output(["sh", "-c", presence.script({number: number + 5900})], text=True)
                    self.assertIn(user, presence.parse(out, [number])[number])
                    ctrl.clipboard("VTM test ✓")
                    end = time.monotonic() + 3
                    while time.monotonic() < end:
                        read = subprocess.run(["xclip", "-selection", "clipboard", "-out"],
                                              capture_output=True, timeout=1)
                        if read.stdout.decode() == "VTM test ✓":
                            break
                        time.sleep(.05)
                    self.assertEqual(read.stdout.decode(), "VTM test ✓")
                    for _ in range(10):
                        self.assertEqual(stream.read_frame().width, ctrl.width)
                    print(f"Verified Wolf {vpn or 'local'} {number} → :{actual} HEVC, input, clipboard and presence", frame.width, frame.height,
                          "independent" if independent else "shared")
                finally:
                    stream.close()
                    ctrl.close()
                time.sleep(1)

    @unittest.skipUnless(os.environ.get("VTM_TEST_GUEST") == "1", "requires two users and displays")
    def test_simultaneous_sessions(self):
        import pwd
        import wolf_stream as wolf
        from video_window import VideoOptions
        import presence
        from contextlib import ExitStack

        login = pwd.getpwuid(os.getuid()).pw_name
        sessions = []
        with ExitStack() as stack:
            for number, name, independent in ((102, login, False), (102, "vtmguest", True), (103, login, True)):
                spec = VideoOptions(number, number + 5900, "", user=name, independent_pointers=independent)
                ctrl, stream, frame = wolf.open_wolf(spec, "127.0.0.1", LocalRemote, lambda *msg: None)
                stack.callback(ctrl.close)
                stack.callback(stream.close)
                sessions.append((ctrl, stream))
                self.assertEqual(frame.width, 800 if number == 102 else 640)
                print("Concurrent Wolf session ready", number, name, frame.width)
            with self.assertRaisesRegex(OSError, "already streaming"):
                wolf.open_wolf(spec, "127.0.0.1", LocalRemote, lambda *msg: None)
            for _ in range(10):
                for ctrl, stream in sessions:
                    self.assertTrue(ctrl.ready)
                    self.assertEqual(stream.read_frame(timeout=4).width, ctrl.width)
            out = subprocess.check_output(["sh", "-c", presence.script({102: 6002, 103: 6003})], text=True)
            result = presence.parse(out, [102, 103])
            self.assertEqual(set(result[102]), {login, "vtmguest"})
            self.assertEqual(result[103], (login,))
            print("Verified simultaneous shared and independent Wolf sessions and profile locking")
