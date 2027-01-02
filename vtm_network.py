"""Private VTM service node. Only the server can exchange an OAuth credential.

The single-use key crosses pinned SSH, then one anonymous stdin pipe. It is
never passed to a shell, a log, the viewer process, the environment or settings.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

import tailnet
import updater

system = tailnet.system
NATIVE = Path(__file__).resolve().parent / "connector" / "dist" / ("vtm-network" + system.EXE)
COMMAND = "/usr/bin/python3 -I /etc/vtm-enroll/enrollment.py --request"
MESSAGES = {
    "denied": "This SSH account is not authorized to register a VTM service.",
    "offline": "Tailscale is offline on the Linux host.",
    "policy": "Check the server's Auth Keys write permission and tag:vtm-client.",
    "account": "The server's Tailscale OAuth credential needs attention.",
    "network": "The server could not contact Tailscale.",
    "wait": "The server already issued a key. Retry in 30 seconds.",
}


class NetworkError(Exception):
    pass


def parse_reply(data):
    match = re.fullmatch(rb"VTM:enrolled ([0-9.]{7,15}) (tskey-auth-[A-Za-z0-9_-]{12,512})\r?\n", data)
    if match and tailnet.is_ip(match[1].decode("ascii")):
        return match[1].decode("ascii"), match[2].decode("ascii")
    code = re.fullmatch(rb"VTM:error ([a-z]+)\r?\n", data)
    raise NetworkError(MESSAGES.get(code[1].decode("ascii") if code else "",
                                    "Server registration is unavailable. Check server/setup-enrollment.sh."))


def executable():
    if NATIVE.is_file():
        return NATIVE
    if updater.FROZEN:
        raise NetworkError("Reinstall VTM to restore the Tailscale component.")
    # Source installs fetch the same digest-verified release asset as the
    # portable build. Never download or execute a command supplied by SSH.
    name = "vtm-network.exe" if system.EXE else "vtm-network-linux-x64"
    version = updater.VERSION
    root = system.DATA_DIR / "network" / version
    path = root / name
    stamp = root / (name + ".sha256")
    try:
        if path.is_file() and stamp.is_file() and path.stat().st_size <= 100 * 1024**2:
            if hashlib.sha256(path.read_bytes()).hexdigest() == stamp.read_text(encoding="ascii"):
                return path
        tag = "v" + version
        release = updater.metadata("/releases/tags/" + tag)
        if release["tag_name"] != tag or release["draft"] or release["prerelease"]:
            raise ValueError()
        asset = next(a for a in release["assets"] if a["name"] == name and a["state"] == "uploaded")
        digest = asset.get("digest") or ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or not 0 < asset["size"] <= 100 * 1024**2:
            raise ValueError()
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as work:
            dest = Path(work) / name
            updater.download(updater.Update(version, f"/releases/download/{tag}/{name}",
                                            digest[7:], asset["size"]), dest)
            dest.chmod(0o700)
            result = subprocess.run([dest, "--check"], capture_output=True, check=True, timeout=10, **system.POPEN)
            if result.stdout.strip() != b"VTM:connector 1":
                raise ValueError()
            os.replace(dest, path)
            tmp = Path(work) / "stamp"
            tmp.write_text(digest[7:], encoding="ascii")
            os.replace(tmp, stamp)
        return path
    except (OSError, ValueError, KeyError, TypeError, StopIteration, updater.UpdateError, subprocess.SubprocessError):
        raise NetworkError("Cannot obtain the verified Tailscale component. Try the portable VTM release.") from None


@dataclass(frozen=True)
class Link:
    host: str       # loopback bridge used by this manager and its viewers
    port: int
    target: str     # address of the authenticated Linux peer on tailscale0


def parse_link(line, target):
    match = re.fullmatch(rb"VTM:network ([.0-9]{7,15}) ([0-9]{1,5})\r?\n", line)
    if match and 0 < int(match[2]) <= 65535:
        address = match[1].decode("ascii")
        try:
            if ipaddress.IPv4Address(address).is_loopback and tailnet.is_ip(target):
                return Link(address, int(match[2]), target)
        except ValueError:
            pass
    raise NetworkError("VTM could not connect to the private network. Check approval and access rules.")


def identity(host, fingerprint, login):
    # A new SSH identity must never reuse the previous server's device state.
    if not fingerprint or not login:
        raise NetworkError("Confirm the server fingerprint before registration.")
    return hashlib.sha256(json.dumps([host, fingerprint, login]).encode("utf-8")).hexdigest()


class Network:
    """One service node for all displays of the same verified login."""
    def __init__(self, job):
        self.job = job
        self.proc = self.link = None
        self.owner = ""
        self.next_try = {}
        self.service_name = ""
        self._checking = threading.Lock()

    def live(self, owner):
        if self.owner == owner and self.proc and self.proc.poll() is None:
            return self.link

    def path_check(self):
        proc = self.proc
        if not proc or not self.link or not self._checking.acquire(blocking=False):
            return "Open a tunnel to check the built-in connection."
        try:
            proc.stdin.write(b"P")
            proc.stdin.flush()
            result = proc.stdout.readline(64).strip()
            if result == b"VTM:path direct":
                return "Direct Tailscale connection over UDP."
            if result == b"VTM:path relay":
                return "Relayed by Tailscale. Video can still work, with higher latency."
        except (OSError, ValueError):
            pass
        finally:
            self._checking.release()
        return "Cannot verify the current Tailscale path."

    def close(self):
        proc, self.proc = self.proc, None
        self.owner, self.link, self.service_name = "", None, ""
        if proc:
            try:
                proc.stdin.close()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait()
            finally:
                proc.stdout.close()

    def open(self, owner, port, stopped, say, issue=None):
        """Without an issue callback, only restore a previously enrolled service."""
        root = system.DATA_DIR / "devices" / owner
        marker = root / "server"
        if self.live(owner):
            return self.link
        if not marker.is_file() and not issue:
            return None
        if time.monotonic() < self.next_try.get(owner, 0) or stopped():
            return None
        self.next_try[owner] = time.monotonic() + 30
        self.close()
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if root.is_symlink() or (not system.EXE and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077)):
                raise NetworkError("Private Tailscale state directory is not secure.")
            say("Preparing built-in Tailscale")
            program = executable()
            if stopped():
                return None
            if marker.is_file():
                target, key = marker.read_text(encoding="ascii").strip(), ""
                if not tailnet.is_ip(target):
                    raise NetworkError("Invalid saved Tailscale address.")
            else:
                say("Registering this VTM service over verified SSH")
                target, key = issue()
            if stopped():
                return None
            say("Connecting built-in Tailscale")
            name = root / "name"
            if not name.exists():
                name.write_text("vtm-" + os.urandom(6).hex(), encoding="ascii")
            service_name = name.read_text(encoding="ascii")
            if not re.fullmatch(r"vtm-[0-9a-f]{12}", service_name):
                raise NetworkError("Invalid VTM service name.")
            state = root / "state"
            state.mkdir(mode=0o700, exist_ok=True)
            if state.is_symlink():
                raise NetworkError("Invalid private Tailscale state.")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("TS_", "TSNET_"))}
            proc = self.proc = subprocess.Popen([program], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.DEVNULL, env=env, **system.POPEN)
            self.job.add(proc)
            proc.stdin.write(json.dumps(dict(Dir=str(state.resolve()), Name=service_name, Target=target,
                                             Port=port, Key=key)).encode("ascii") + b"\n")
            proc.stdin.flush()
            del key
            ready = queue.Queue()

            def read():
                try:
                    ready.put(proc.stdout.readline(128))
                except (OSError, ValueError):
                    ready.put(b"")

            threading.Thread(target=read, daemon=True).start()
            deadline = time.monotonic() + 30
            while not stopped() and time.monotonic() < deadline:
                try:
                    line = ready.get(timeout=.15)
                except queue.Empty:
                    continue
                link = parse_link(line, target)
                if not marker.is_file():
                    with marker.open("x", encoding="ascii") as output:
                        output.write(target)
                self.owner, self.link, self.service_name = owner, link, service_name
                self.next_try.pop(owner, None)
                return link
            raise NetworkError("Tailscale service connection timed out.")
        except (OSError, ValueError, subprocess.SubprocessError):
            raise NetworkError("Could not start the built-in Tailscale service.") from None
        finally:
            if not self.link:
                self.close()
