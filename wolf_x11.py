"""Server-side input for Wolf. Sent with mpx_server.py over the verified SSH session."""
import base64
import collections
import ctypes
import fcntl
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import mpx_server as mpx

ROOT = Path("/etc/vtm-wolf/users")
MAX_TEXT = 256 * 1024


class Clipboard:
    """Keep xclip and slow selection owners off the input thread."""

    def __init__(self):
        self.incoming = collections.deque(maxlen=1)
        self.outgoing = collections.deque(maxlen=1)
        self.changed = threading.Event()
        if shutil.which("xclip"):
            threading.Thread(target=self.worker, daemon=True).start()

    def put(self, data):
        if len(data) <= (MAX_TEXT + 2) // 3 * 4:
            self.incoming.append(base64.b64decode(data, validate=True))
            self.changed.set()

    def take(self):
        return self.outgoing.pop() if self.outgoing else b""

    def worker(self):
        last = None
        cmd = ["xclip", "-selection", "clipboard"]
        while True:
            self.changed.wait(.6)
            self.changed.clear()
            try:
                if self.incoming:
                    last = self.incoming.pop()
                    subprocess.run(cmd + ["-in"], input=last, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=1, check=True)
                else:
                    # Do not keep arbitrarily large selections in memory.
                    value = subprocess.check_output(
                        ["sh", "-c", "xclip -selection clipboard -out | head -c 262145"],
                        stderr=subprocess.DEVNULL, timeout=1)
                    if last is not None and value and value != last and len(value) <= MAX_TEXT:
                        self.outgoing.append(b"VTM:clip " + base64.b64encode(value) + b"\n")
                    last = value
            except (OSError, subprocess.SubprocessError):
                continue


class Input(mpx.Pointers):
    def __init__(self, mode, label, cursor):
        super().__init__()
        self.mode = mode
        self.cursor = cursor
        self.core_id, keyboard = self.masters()[b"Virtual core pointer"]
        if mode == "shared":
            self.id, self.keyboard.id = self.core_id, keyboard
            self.choose(self.display, 0, self.id)
            self.check_selected()
        elif mode == "independent":
            self.start(label.encode("ascii"))

    def snapshot(self):
        if self.mode == "independent":
            return super().snapshot()
        if self.cursor:
            pos = self.position(self.core_id)
            if pos is not None:
                return [["000000000000", "Shared", *pos]]
        return []

    def close(self):
        try:
            if self.mode == "shared":
                self.check_selected()
                self.keyboard.release()
                for i in range(7):
                    if self.mask & (1 << i):
                        self.button(self.display, i + 1, 0, 0)
                self.sync(self.display, 0)
        finally:
            super().close()


def run():
    display, mode, label, cursor = sys.argv[1:5]
    tail_ip = sys.argv[5] if len(sys.argv) > 5 else ""
    if display not in ("102", "103", "104", "105") or mode not in ("shared", "independent", "view", "watch"):
        raise ValueError("Invalid request")
    folder = ROOT / pwd.getpwuid(os.getuid()).pw_name
    # The certificate identifies one Wolf session. Never hijack a running
    # desktop by silently resuming a session from a second computer.
    with (folder / (display + ".json")).open("rb") as f:
        # A speed or viewer change can open the replacement before the old
        # SSH channel has finished its cleanup. Keep the existing owner safe.
        deadline = time.monotonic() + 1.2
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    print("VTM:busy", flush=True)
                    return
                time.sleep(.05)
        profile = json.loads(f.read(65536))
        number = profile.get("x11", int(display))
        if type(number) is not int or not 0 <= number <= 65535:
            raise ValueError("Invalid X11 display")
        os.environ.update(DISPLAY=f":{number}", XAUTHORITY=str(folder / "Xauthority"))
        pointers = Input("independent" if mode == "independent" else mode, label, cursor == "1")
        try:
            if mode == "watch":
                pointers.mode = "independent"  # collect peers, never create a device
            for sig in (signal.SIGHUP, signal.SIGTERM):
                signal.signal(sig, mpx.stop)
            ctypes.CDLL(None).prctl(15, ("vtm-wolf-" + display).encode(), 0, 0, 0)
            if tail_ip and tail_ip == profile.get("tailscale_ip"):
                # This login has a native Wolf binding on the verified VPN endpoint.
                # Keep the installed profile unchanged for simultaneous SSH sessions.
                profile["ssh_video"] = False
            elif profile.get("ssh_video") is True:
                # The relay performs mutual TLS locally. Keep key material here.
                profile = {k: profile[k] for k in ("version", "app", "width", "height", "ssh_video")}
            print("VTM:profile " + json.dumps(profile, separators=(",", ":")), flush=True)
            mpx.serve(pointers, Clipboard())
        finally:
            pointers.close()


if __name__ == "__main__":
    run()
