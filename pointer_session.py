"""Independent pointer input and peer positions over a dedicated SSH channel."""
from __future__ import annotations

import json
import queue
import re
import secrets
import shlex
import threading
import time
from pathlib import Path

SERVER = Path(__file__).with_name("mpx_server.py")
USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
UNAVAILABLE = "Separate mouse unavailable. Check X11, XInput 2, XTEST and Python 3 on the server."


def command(prefix, user, session, view_only):
    if not USER.fullmatch(user) or not re.fullmatch("[0-9a-f]{12}", session):
        raise ValueError("Invalid pointer identity")
    name = "-" if view_only else f"VTM-{session}-{user}"
    # A single argument to the remote shell, including on Windows (no cmd.exe).
    code = shlex.quote(SERVER.read_text(encoding="utf-8"))
    return ('command -v python3 >/dev/null || { echo VTM:nopython >&2; exit 3; }; '
            + prefix + f'export DISPLAY="$D"; exec python3 -I -u -c {code} {name}')


def parse(line, session):
    rows = json.loads(line)
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("Invalid pointer list")
    result = []
    for key, name, x, y, mask in rows:
        if not (re.fullmatch("[0-9a-f]{12}", key) and USER.fullmatch(name)
                and all(type(n) is int and 0 <= n < 65536 for n in (x, y, mask))):
            raise ValueError("Invalid pointer")
        if key != session:
            result.append((key, name, x, y, mask))
    return sorted(result)


class PointerSession:
    """Keep plink I/O off the drawing thread. Never fall back to shared VNC input."""

    def __init__(self, options, start, post):
        self.options, self.start, self.post = options, start, post
        self.key = secrets.token_hex(6)
        self.outgoing = queue.Queue(maxsize=128)
        self.stopped = threading.Event()
        self.ready = False
        self.remote = None
        self.deadline = 0

    def open(self, prefix, user):
        self.deadline = time.monotonic() + 20
        threading.Thread(target=self._run, args=(prefix, user), daemon=True).start()

    def _run(self, prefix, user):
        detail = UNAVAILABLE
        try:
            script = command(prefix, self.options.user, self.key, self.options.view_only)
            retried = False
            while not self.stopped.is_set():
                remote = self.remote = self.start(script, user)
                try:
                    notes = []

                    def read_errors(source, messages):
                        for line in source.messages():
                            if line.startswith("VTM:"):
                                messages.append(line)

                    errors = threading.Thread(target=read_errors, args=(remote, notes), daemon=True)
                    errors.start()
                    if self.stopped.is_set():
                        return
                    while not self.stopped.is_set():
                        line = remote.stdout.readline(65537)
                        if not line:
                            break
                        if len(line) > 65536:
                            raise ValueError("Oversized response")
                        if not line.startswith(b"VTM:peers "):
                            continue
                        peers = parse(line[10:], self.key)
                        self.deadline = time.monotonic() + 12
                        if not self.ready:
                            self.ready = True
                            threading.Thread(target=self._write, args=(remote,), daemon=True).start()
                        self.post("peers", peers)
                    errors.join(timeout=1)
                    denied = next((msg[10:].strip() for msg in notes if msg.startswith("VTM:denied")), "")
                    if (not retried and not self.ready and denied
                            and denied != user and denied in self.options.users):
                        user, retried = denied, True  # one retry as a configured screen owner
                        continue
                    if remote.explain():
                        detail = "Mouse SSH connection failed. Check your login and the server key."
                    elif denied:
                        detail = "Mouse access denied by X11. Check the display owner's permissions."
                    elif "VTM:noscreen" in notes:
                        detail = "Independent pointers need an accessible X11 display."
                    elif self.ready:
                        detail = "Mouse disconnected. Reopen this display to reconnect."
                    break
                finally:
                    remote.close()
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        finally:
            self._fail(detail)

    def _write(self, remote):
        try:
            while not self.stopped.is_set():
                try:
                    data = self.outgoing.get(timeout=2)
                except queue.Empty:
                    data = b".\n"
                if data is None or self.stopped.is_set():
                    return
                remote.stdin.write(data)
                remote.stdin.flush()
        except (OSError, ValueError):
            self._fail("Mouse link interrupted. Reopen this display to reconnect.")

    def send(self, x, y, buttons):
        if self.ready and not self.options.view_only and not self.stopped.is_set():
            try:
                self.outgoing.put_nowait(f"{x} {y} {buttons}\n".encode("ascii"))
            except queue.Full:
                # A dropped button-up could leave a drag active.
                self._fail("Mouse link stalled. Reopen this display to reconnect.")

    def check(self):
        if time.monotonic() > self.deadline:
            self._fail("Mouse link timed out. Check SSH and reopen this display.")

    def _fail(self, detail):
        if not self.stopped.is_set():
            self.post("pointer_error", detail)
            self.close()

    def close(self):
        if not self.stopped.is_set():
            self.stopped.set()
            self.ready = False
            try:
                self.outgoing.put_nowait(None)
            except queue.Full:
                pass
            if self.remote:
                self.remote.close()
