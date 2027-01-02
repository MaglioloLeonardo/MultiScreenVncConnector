"""Exercise the installed receiver over pipes and a loopback RTSP socket."""

from pathlib import Path
import socket
import subprocess
import sys
import unittest


EXE = Path(__file__).parent / "dist" / ("vtm-moonlight.exe" if sys.platform == "win32" else "vtm-moonlight")
TEST_KEY = "00112233445566778899aabbccddeeff"


def startup(port):
    fields = ["VTM1", "127.0.0.1", "7.1.431.-1", "3.23.0.74", f"rtsp://192.0.2.1:{port}",
              "257", "1920", "1080", "60", "8000", TEST_KEY, "4294967295"]
    return ("\n".join(fields) + "\n").encode("ascii")


class Receiver(unittest.TestCase):
    def test_check(self):
        result = subprocess.run([EXE, "--check"], capture_output=True, timeout=5, check=True)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))

    def test_bad_input_never_echoed(self):
        good = startup(48010)
        for bad in (b"", good[:-1], good.replace(b"\n257\n", b"\n1\n"),
                    good.replace(b"1920", b"0"), good.replace(b"4294967295", b"4294967296"),
                    good.replace(b"VTM1", b"A" * 256), good.replace(TEST_KEY.encode(), b"invalid")):
            result = subprocess.run([EXE], input=bad, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr.strip(), b"Invalid Moonlight startup data or missing HEVC support")

    def test_session_selection_and_interrupt(self):
        # The target in OPTIONS must identify the session, while the actual
        # socket connects to 127.0.0.1. Never acknowledge the request.
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(5)
            port = server.getsockname()[1]
            with subprocess.Popen([EXE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    proc.stdin.write(startup(port))
                    proc.stdin.flush()
                    while True:
                        conn, _ = server.accept()
                        with conn:
                            conn.settimeout(5)
                            request = conn.recv(4096)
                            if not request:
                                continue  # An optional name-resolution probe.
                            while b"\r\n\r\n" not in request:
                                more = conn.recv(4096)
                                self.assertTrue(more)
                                request += more
                            self.assertIn(f"OPTIONS rtsp://192.0.2.1:{port} RTSP/1.0".encode(), request)
                            self.assertIn(b"Host: 192.0.2.1", request)
                            self.assertNotIn(TEST_KEY.encode(), request)
                            proc.stdin.close()
                            self.assertEqual(proc.wait(timeout=3), 0)
                            self.assertEqual(proc.stdout.read(), b"")
                            self.assertEqual(proc.stderr.read(), b"")
                            break
                finally:
                    if proc.poll() is None:
                        proc.kill()


if __name__ == "__main__":
    unittest.main()
