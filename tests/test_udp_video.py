"""Tests for authenticated H.265 transport. The loopback test never opens an X display."""
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import udp_sender as sender
import udp_video as video
import video_window


OPTIONS = video_window.VideoOptions(102, 6002, "private VNC password", user="viewer", users=("owner",))


class Protocol(unittest.TestCase):
    def test_address_list_is_bounded_and_interleaves_address_families(self):
        v4, v6 = socket.AF_INET, socket.AF_INET6
        records = [(family, 0, 0, "", (ip, 0)) for family, ip in (
            (v6, "::1"), (v6, "::1"), (v6, "::2"), (v6, "::3"), (v4, "127.0.0.1"))]
        with mock.patch.object(socket, "getaddrinfo", return_value=records):
            self.assertEqual(list(video._destinations("test")),
                             [(v6, ("::1", 0)), (v4, ("127.0.0.1", 0)), (v6, ("::2", 0))])

    def test_retries_a_second_address_with_fresh_ssh_session(self):
        hosts = [(socket.AF_INET6, ("::1", 0, 0, 0)), (socket.AF_INET, ("127.0.0.1", 0))]
        tried = []

        def start(command, login):
            remote = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO(
                b"VTM:noipv6\n" if not tried else b"VTM:noffmpeg\n"))
            remote.messages.return_value = []
            tried.append(remote)
            return remote

        with mock.patch.object(video, "_destinations", return_value=hosts), self.assertRaisesRegex(OSError, "FFmpeg"):
            video.open_stream(OPTIONS, 5902, "dual.test", 320, 180, start)
        self.assertEqual(len(tried), 2)
        for remote in tried:
            remote.close.assert_called_once()
        self.assertNotEqual(*[r.stdin.getvalue()[-64:] for r in tried])

    def test_blocked_udp_does_not_consume_the_capture_timeout(self):
        stream = video._Stream(OPTIONS, 5902, "example", 320, 180, None)
        sock = mock.Mock()
        sock.recv.side_effect = socket.timeout
        with mock.patch.object(time, "monotonic", side_effect=[0, 0, 0, 0, 0, 2, 2, 2]), \
                self.assertRaises(video._PathUnavailable):
            next(stream._chunks(sock, threading.Event(), mock.Mock(), mock.Mock()))
        self.assertFalse(stream._reachable)

    def test_only_challenged_peer_can_start_capture(self):
        control, media = sender.Cipher(os.urandom(32)), sender.Cipher(os.urandom(32))
        sock = mock.Mock()
        peer, other = ("127.0.0.1", 5001), ("127.0.0.1", 5002)
        token = os.urandom(32)
        probe = control.seal(sender.PROBE)
        sock.recvfrom.side_effect = [(b"invalid", other), (probe, peer), (probe, other),
                                     (control.seal(token), other), (control.seal(b"wrong"), peer)]
        ready = [([sock], [], [])] * 5 + [([0], [], [])]
        with mock.patch.object(sender.select, "select", side_effect=ready), \
                mock.patch.object(os, "urandom", return_value=token), \
                mock.patch.object(subprocess, "Popen") as spawn:
            sender._serve(sock, control, media, "unused")
        spawn.assert_not_called()
        sock.sendto.assert_called_once()
        response, address = sock.sendto.call_args.args
        self.assertEqual(address, peer)
        self.assertEqual(media.open(response), (0, token))

    def test_authentication(self):
        key = os.urandom(32)
        enc, dec = sender.Cipher(key), sender.Cipher(key)
        packet = enc.seal(b"desktop" * 10)
        self.assertNotIn(b"desktop", packet)
        self.assertEqual(dec.open(packet), (0, b"desktop" * 10))
        self.assertNotEqual(enc.seal(b"desktop" * 10), packet)
        for i in (0, 12, len(packet) - 1):
            damaged = bytearray(packet)
            damaged[i] ^= 1
            self.assertEqual(dec.open(bytes(damaged)), (-1, b""))
        self.assertEqual(sender.Cipher(os.urandom(32)).open(packet), (-1, b""))
        self.assertEqual(dec.open(b""), (-1, b""))
        self.assertEqual(dec.open(bytes(sender.MTU + 1)), (-1, b""))

    def test_reorder_request_and_duplicate(self):
        packets, requests = video._Reorder(), []
        packets.push(2, b"second", 0)
        self.assertEqual(list(packets.drain(0, requests.append)), [])
        self.assertFalse(requests)
        self.assertEqual(list(packets.drain(0.010, requests.append)), [])
        self.assertEqual(requests, [[1]])
        packets.push(1, b"first", 0.020)
        self.assertEqual(list(packets.drain(0.020, requests.append)), [b"first", b"second"])
        packets.push(1, b"first", 0.025)
        self.assertEqual(list(packets.drain(0.025, requests.append)), [])

    def test_expire_gap_and_bound_pending_packets(self):
        packets = video._Reorder()
        packets.push(3, b"third", 0)
        packets.push(5, b"fifth", 0.01)
        self.assertEqual(list(packets.drain(0, self.fail)), [])
        self.assertEqual(list(packets.drain(0.1, self.fail)), [None, b"third", None, b"fifth"])
        packets.push(5000, b"far ahead", 0.1)
        self.assertEqual(list(packets.drain(0.1, self.fail)), [None, b"far ahead"])
        self.assertFalse(packets.pending)

    def test_split_delimiters_and_resume_at_next_keyframe(self):
        aud, vps = b"\0\0\1F", b"\0\0\1@"
        key, delta = aud + vps + b"key", aud + b"delta"
        raw = key + delta + aud
        parts = [raw[i:i+1] for i in range(len(raw))]
        self.assertEqual(list(video._units(parts + [None, delta, raw])),
                         [key, delta, None, key, delta])

    def test_invalid_port_and_fresh_keys_on_ssh_stdin(self):
        def start(command, user):
            self.assertIn("VTM-UDP", command)
            self.assertLess(len(command), 1024)
            self.assertNotIn(OPTIONS.password, command)
            self.assertEqual(user, OPTIONS.user)
            remote = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b"VTM:UDP 53\n"))
            remote.messages.return_value = []
            calls.append(remote)
            return remote

        calls = []
        for _ in range(2):
            with self.assertRaisesRegex(OSError, "UDP sender"):
                video.open_stream(OPTIONS, 5902, "127.0.0.1", 320, 180, start)
        for remote in calls:
            remote.close.assert_called_once()
            payload = remote.stdin.getvalue()
            self.assertNotIn(OPTIONS.password.encode(), payload)
            self.assertIn(b"-bsf:v hevc_metadata=aud=insert", payload)
            self.assertIn(b"-g 30 -bf 0", payload)
            self.assertIn(b"-video_size 320x180", payload)
        self.assertNotEqual(calls[0].stdin.getvalue()[-64:], calls[1].stdin.getvalue()[-64:])

    def test_ssh_stall_is_bounded_and_closed(self):
        closed = threading.Event()
        remote = mock.Mock()
        remote.messages.return_value = []
        remote.stdout.readline.side_effect = lambda _: closed.wait(5) and b""
        remote.close.side_effect = closed.set
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            video.open_stream(OPTIONS, 5902, "127.0.0.1", 320, 180, lambda *_: remote, timeout=0.25)
        self.assertLess(time.monotonic() - start, 1.5)
        remote.close.assert_called_once()

    def test_retry_only_known_display_owner(self):
        for owner, expected in (("other", ["viewer"]), ("owner", ["viewer", "owner"])):
            users = []

            def start(command, user):
                users.append(user)
                remote = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO())
                remote.messages.return_value = [f"VTM:denied {owner}"]
                return remote

            with self.assertRaisesRegex(OSError, "X11 denied"):
                video.open_stream(OPTIONS, 5902, "127.0.0.1", 320, 180, start)
            self.assertEqual(users, expected)


class _LocalSSH:
    """Run the exact SSH bootstrap command locally, including its binary stdin."""

    def __init__(self, command, user):
        self.proc = subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.stdin, self.stdout = self.proc.stdin, self.proc.stdout
        self.notes = []

    def messages(self):
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            self.notes.append(line)
            yield line

    def close(self):
        self.stdin.close()   # EOF on SSH
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            raise
        finally:
            self.stdout.close()
            self.proc.stderr.close()


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("ffmpeg"),
                     "Requires Linux and FFmpeg with libx265")
class Loopback(unittest.TestCase):
    @unittest.skipUnless(Path("/usr/bin/ffmpeg").is_file(), "needs distribution FFmpeg")
    def test_shadowed_ffmpeg_falls_back_to_system_build(self):
        with tempfile.TemporaryDirectory() as folder:
            broken = Path(folder) / "ffmpeg"
            broken.write_text("#!/bin/sh\nexit 1\n")
            broken.chmod(0o700)
            for udp in (False, True):
                script = video_window.video_script(OPTIONS, 6002, 1920, 1080, udp=udp)
                prefix = script.split("I=$(ss", 1)[0]
                result = subprocess.run(["sh", "-c", prefix + "command -v ffmpeg"],
                                        env=dict(os.environ, PATH=folder + ":/usr/bin:/bin"),
                                        check=True, capture_output=True, text=True)
                self.assertEqual(result.stdout.strip(), "/usr/bin/ffmpeg")

    def test_two_live_h265_sessions(self):
        # Use the real CPU encoder settings, substituting a generated pattern for X11.
        script = video_window.video_script(OPTIONS, 5902, 320, 180, udp=True)
        cpu = script[script.rindex("exec ffmpeg "):]
        cpu, substitutions = re.subn(r"-fflags nobuffer -f x11grab .*? -i \$D ",
                                     "-re -f lavfi -i testsrc2=s=320x180:r=30 ", cpu)
        self.assertEqual(substitutions, 1)
        self.assertIn("libx265", cpu)
        cpu = cpu.replace("-x265-params ", "-x265-params pools=1:")
        remotes = []

        def start(command, user):
            remotes.append(_LocalSSH(command, user))
            return remotes[-1]

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM):
                pass
        except PermissionError:
            self.skipTest("UDP sockets unavailable in this sandbox")
        streams = []
        with mock.patch.object(video_window, "video_script", return_value="echo VTM:cpu >&2; " + cpu):
            try:
                for _ in range(2):
                    stream = video.open_stream(OPTIONS, 5902, "127.0.0.1", 320, 180, start)
                    streams.append(stream)
                    self.assertEqual(stream.encoder, "cpu")
                    first = stream.read_frame(timeout=0)
                    self.assertEqual((first.width, first.height), (320, 180))
                    self.assertTrue(first.key_frame)
                    self.assertGreater(stream.bytes, 1200)
                streams[0].close()
                before = streams[1].bytes
                streams[1].read_frame()
                streams[1].read_frame()
                self.assertGreater(streams[1].bytes, before)
            except OSError as exc:
                self.fail(f"{exc} ({[remote.notes for remote in remotes]})")
            finally:
                for stream in streams:
                    stream.close()
        for remote in remotes:
            self.assertEqual(remote.proc.returncode, 0)
        with self.assertRaises(OSError):
            streams[0].read_frame()


    @unittest.skipUnless(os.environ.get("VTM_TEST_VNC_SOCKET"), "requires disposable TigerVNC socket")
    def test_control_and_capture_same_x11_display(self):
        import tkinter as tk

        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.overrideredirect(True)
        root.geometry("360x300+0+0")
        root.config(background="red")
        hits, typed = [], []
        root.bind("<KeyPress>", lambda event: typed.append(event.keysym))

        def activated(event):
            hits.append((event.x, event.y))
            root.config(background="blue")

        root.bind("<ButtonRelease-1>", activated)
        root.update()
        root.focus_force()
        rfb = video_window.RfbInput.__new__(video_window.RfbInput)
        rfb.sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(rfb.close)
        rfb.sock.settimeout(4)
        rfb.sock.connect(os.environ["VTM_TEST_VNC_SOCKET"])
        rfb.levels = None
        rfb.handshake()
        display = int(os.environ["DISPLAY"].lstrip(":").split(".")[0])
        managed = int(os.environ.get("VTM_TEST_LOGICAL_DISPLAY", display))
        port = 5900 + managed if managed != display else 6004
        ip = os.environ.get("VTM_TEST_TAIL_IP", "")
        opt = video_window.VideoOptions(managed, port, "", user="tester", backend="udp",
                                        media_host=ip or "127.0.0.1", tailscale=bool(ip))
        with mock.patch.object(video_window, "RfbInput", return_value=rfb):
            w = video_window.VideoWindow(opt, port, None, _LocalSSH)
            w.connect()
        self.addCleanup(w.stream.close)

        def pixel():
            frame = w.stream.read_frame()
            plane = frame.reformat(format="rgb24").planes[0]
            offset = 120 * plane.line_size + 300
            return bytes(memoryview(plane)[offset:offset + 3])

        self.assertGreater(pixel()[0], 175)
        w.pos = 100, 120
        w.send_pointer(1)
        w.send_pointer(0)
        end = time.monotonic() + 4
        while time.monotonic() < end:
            root.update()
            color = pixel()
            if color[2] > 170:
                break
        self.assertEqual(hits, [(100, 120)])
        self.assertGreater(color[2], 170, color)
        w.send_key(True, ord("a"))
        w.send_key(False, ord("a"))
        end = time.monotonic() + 2
        while not typed and time.monotonic() < end:
            root.update()
            time.sleep(.005)
        self.assertEqual(typed, ["a"])
        print(f"Verified RFB click, keyboard and encrypted UDP video on {managed} → X11 :{display}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
