"""Wolf session ownership, X11 input, cursors and clipboard on verified SSH."""
from __future__ import annotations

import base64
import json
import shlex
import threading
import time
from pathlib import Path

import tailnet
from pointer_session import PointerSession, SERVER, USER, parse


def bootstrap(options, key):
    if options.disp not in range(102, 106) or not USER.fullmatch(options.user):
        raise OSError("Invalid display or Wolf account")
    mode = ("watch" if options.independent_pointers else "view") if options.view_only else (
        "independent" if options.independent_pointers else "shared")
    # Keep secrets out of the command line and stay below Windows' argument
    # size limit. Only the two public Python modules go over the input pipe.
    ip = (options.service_ip or options.media_host) if options.tailscale else ""
    if options.tailscale and (options.rustdesk or not tailnet.is_ip(ip)):
        raise OSError("Invalid Tailscale video address")
    first = SERVER.read_bytes()
    second = Path(__file__).with_name("wolf_x11.py").read_bytes()
    loader = ("import sys,types,signal; signal.alarm(12); "
              "m=sys.modules['mpx_server']=types.ModuleType('mpx_server'); "
              f"exec(sys.stdin.buffer.read({len(first)}),vars(m)); "
              f"src=sys.stdin.buffer.read({len(second)}); signal.alarm(0); exec(src)")
    # A missing profile is normal on pre-3.0 servers. Do not interrogate
    # other accounts or pair devices on behalf of an unprovisioned user.
    cmd = ('folder="/etc/vtm-wolf/users/$(id -un)"; '
           'test -d /etc/vtm-wolf/users || { echo VTM:missing; exit 0; }; '
           'test -x "$folder" || { echo VTM:denied; exit 0; }; '
           f'test -f "$folder/{options.disp}.json" || {{ echo VTM:screen; exit 0; }}; '
           f'test -r "$folder/{options.disp}.json" && test -r "$folder/Xauthority" || '
           '{ echo VTM:denied; exit 0; }; echo VTM:load; '
           f"exec python3 -I -u -c {shlex.quote(loader)} {options.disp} {mode} "
           f"VTM-{key}-{options.user} {int(options.show_remote_cursor)}")
    if ip:
        cmd += " " + shlex.quote(ip)
    return cmd, first + second


class WolfControl(PointerSession):
    """Same ordered pointer protocol for core and MPX input. Never opens RFB."""
    images = None

    def connect(self, timeout=7):
        command, payload = bootstrap(self.options, self.key)
        remote = self.remote = self.start(command, self.options.user)
        timer = threading.Timer(timeout, self.close)
        timer.daemon = True
        timer.start()

        def drain():
            for _ in remote.messages():
                pass

        threading.Thread(target=drain, daemon=True).start()
        try:
            # Wait for the remote host before writing the two modules. A
            # 2.x server can decline immediately without filling plink's pipe.
            marker = remote.stdout.readline(128).strip()
            if marker != b"VTM:load":
                if self.stopped.is_set():
                    raise OSError("Wolf setup check timed out over SSH")
                if marker == b"VTM:denied":
                    raise OSError("This SSH login has no access to the Wolf profile. "
                                  "Ask the server administrator to check its permissions.")
                if marker in (b"VTM:missing", b"VTM:screen"):
                    reason = ("Wolf is not configured on the Linux server" if marker == b"VTM:missing"
                              else f"No Wolf profile for display :{self.options.disp} on this server")
                    args = " --tailscale" if self.options.tailscale or self.options.rustdesk else " --direct"
                    raise OSError(reason + ". On the Linux host, the desktop owner must run this from "
                                  "the extracted server release for X11 :2 to :5:\n\n"
                                  f"bash server/setup-desktop.sh{args} --autostart\n\n"
                                  "Include --user LOGIN for each additional trusted user. "
                                  "Select Auto for automatic VNC fallback.")
                raise OSError("Wolf could not verify the remote profile. Check the SSH connection and login.")
            remote.stdin.write(payload)
            remote.stdin.flush()
            line = remote.stdout.readline(65537)
            if line == b"VTM:busy\n":
                raise OSError("This Wolf profile is already streaming")
            if not line.startswith(b"VTM:profile ") or len(line) > 65536:
                raise OSError("Wolf control could not access the X11 display")
            profile = json.loads(line[12:])
            if self.stopped.is_set():
                raise OSError("Wolf control timed out")
            self.deadline = time.monotonic() + 12
            self.ready = True
            for func in (self._write, self._read):
                threading.Thread(target=func, args=(remote,), daemon=True).start()
            return profile
        except (ValueError, RecursionError):
            self.close()
            raise OSError("Invalid Wolf profile") from None
        except OSError:
            self.close()
            raise
        finally:
            timer.cancel()

    def _read(self, remote):
        try:
            while not self.stopped.is_set():
                line = remote.stdout.readline(360001)
                if not line or len(line) > 360000:
                    break
                if line.startswith(b"VTM:peers "):
                    self.deadline = time.monotonic() + 12
                    self.post("peers", parse(line[10:], self.key))
                elif line.startswith(b"VTM:clip "):
                    text = base64.b64decode(line[9:].strip(), validate=True).decode("utf-8", "replace")
                    self.post("clip", text)
                elif line.startswith(b"VTM:unmapped"):
                    self.post("unmapped")
        except (ValueError, OSError, TypeError, RecursionError):
            pass
        self._fail("Wolf input disconnected.")

    def pointer(self, x, y, buttons):
        self.send(x, y, buttons)

    def clipboard(self, text):
        data = text.encode("utf-8")
        if len(data) <= 256 * 1024:
            self._enqueue("c " + base64.b64encode(data).decode("ascii") + "\n")
