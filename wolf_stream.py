"""Wolf GameStream: pinned mutual TLS, native Moonlight transport and HEVC decoding."""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import socket
import os
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import updater
from wolf_control import WolfControl
from wolf_session import GameStream

if sys.platform == "win32":
    import system_windows as system
else:
    import system_linux as system

PROGRAM = "vtm-moonlight" + system.EXE
NATIVE = Path(__file__).resolve().parent / "native" / "dist" / PROGRAM
FRAME_LIMIT = 32 * 1024 * 1024


PRIVATE = tuple(ipaddress.ip_network(net) for net in
                ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"))


def direct_host(name):
    """RTSP and the Wolf media channel require a trusted LAN or VPN.

    Resolve once and share the selected address between HTTPS and Moonlight.
    This also keeps a second DNS lookup from silently switching routes.
    """
    for entry in socket.getaddrinfo(name, None, family=socket.AF_INET, type=socket.SOCK_STREAM):
        address = ipaddress.IPv4Address(entry[4][0])
        if any(address in net for net in PRIVATE):
            return str(address)
    raise OSError("Wolf needs a private IPv4 address. Configure media_host on a trusted LAN or VPN.")


def receiver():
    """Frozen apps carry the receiver. Source updates get the matching verified release asset."""
    if NATIVE.is_file():
        return NATIVE
    if updater.FROZEN:
        raise OSError("Reinstall the program to restore its Moonlight receiver")
    version = updater.VERSION
    folder = system.DATA_DIR / "media" / version
    name = PROGRAM if system.EXE else PROGRAM + "-linux-x64"
    path = folder / name
    stamp = folder / (name + ".sha256")
    try:
        if path.is_file() and stamp.is_file() and path.stat().st_size <= 48 * 1024 * 1024:
            if hashlib.sha256(path.read_bytes()).hexdigest() == stamp.read_text(encoding="ascii"):
                return path
        tag = "v" + version
        release = updater.metadata("/releases/tags/" + tag)
        if release["tag_name"] != tag or release["draft"] or release["prerelease"]:
            raise ValueError()
        asset = next(a for a in release["assets"] if a["name"] == name and a["state"] == "uploaded")
        digest = asset.get("digest") or ""
        if not re.fullmatch("sha256:[0-9a-f]{64}", digest) or not 0 < asset["size"] <= 48 * 1024 * 1024:
            raise ValueError()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            dest = Path(temp) / name
            updater.download(updater.Update(version, f"/releases/download/{tag}/{name}",
                                            digest[7:], asset["size"]), dest)
            dest.chmod(0o700)
            subprocess.run([dest, "--check"], check=True, timeout=6, **system.POPEN)
            try:
                os.replace(dest, path)
            except PermissionError:
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest[7:]:
                    raise
            record = Path(temp) / "hash"
            record.write_text(digest[7:], encoding="ascii")
            os.replace(record, stamp)
        return path
    except (OSError, ValueError, KeyError, TypeError, StopIteration, updater.UpdateError, subprocess.SubprocessError):
        raise OSError("The verified Moonlight receiver is unavailable") from None


class WolfStream:
    """One receiver per viewer, with a single-slot decoded frame queue."""
    encoder = "Moonlight"

    def __init__(self, session, exe, mbit):
        self.session = session
        self.process = None
        self.job = system.ChildJob()
        try:
            start = session.launch(mbit)
            self.process = proc = subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                   stderr=None if os.getenv("VTM_TEST_WOLF") else subprocess.DEVNULL,
                                                   **system.POPEN)
            self.job.add(proc)
            proc.stdin.write(start)
            proc.stdin.flush()
            self._start_decoder()
        except BaseException:
            self.close()
            raise

    def _start_decoder(self):
        self.bytes = 0
        self.frames = queue.Queue(maxsize=1)
        threading.Thread(target=self._decode, args=(self.process,), daemon=True).start()

    def _offer(self, frame):
        try:
            self.frames.get_nowait()
        except queue.Empty:
            pass
        self.frames.put_nowait(frame)

    def _decode(self, proc):
        import av
        try:
            codec = av.CodecContext.create("hevc", "r")
            codec.thread_type = "SLICE"
            codec.flags = int(codec.flags) | 0x80000
            while True:
                prefix = proc.stdout.read(4)
                if len(prefix) != 4:
                    break
                n, = struct.unpack("!I", prefix)
                if not 0 < n <= FRAME_LIMIT:
                    break
                data = proc.stdout.read(n)
                if len(data) != n:
                    break
                self.bytes += n
                try:
                    for frame in codec.decode(av.Packet(data)):
                        self._offer(frame)
                except av.error.InvalidDataError:
                    proc.stdin.write(b"I\n")
                    proc.stdin.flush()
        except (ValueError, OSError, av.error.FFmpegError):
            pass
        finally:
            self._offer(None)

    def read_frame(self, timeout=5):
        try:
            frame = self.frames.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("Wolf video timed out") from None
        if frame is None:
            raise OSError("The Moonlight receiver stopped")
        return frame

    def close(self):
        proc, self.process = self.process, None
        if proc:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        self.job.close()
        self.session.close()


class RelayedWolfStream(WolfStream):
    """Moonlight runs on the display host. Plink carries its framed HEVC output."""
    encoder = "Moonlight · SSH"
    relayed = True

    def __init__(self, options, start_remote):
        if options.disp not in range(102, 106) or not 1 <= int(options.mbit) <= 100:
            raise OSError("Invalid Wolf relay options")
        command = f"exec python3 -I -u /etc/vtm-wolf/relay.py {int(options.disp)} {int(options.mbit)}"
        self.process = remote = start_remote(command, options.user)
        try:
            def drain():
                for _ in remote.messages():
                    pass

            threading.Thread(target=drain, daemon=True).start()
            self._start_decoder()
        except BaseException:
            self.close()
            raise

    def close(self):
        remote, self.process = self.process, None
        if remote:
            remote.close()


def open_wolf(options, host, start_remote, post):
    control = WolfControl(options, start_remote, post)
    stream = None
    try:
        profile = control.connect()
        target = options.service_ip or host
        if options.tailscale and (profile.get("ssh_video") is True or profile.get("tailscale_ip", target) != target):
            raise OSError("Wolf is not listening on this Tailscale address. Check the server's "
                          "Tailscale sign-in and the --tailscale setup.")
        if profile.get("ssh_video") is True:
            if profile.get("version") != 1 or profile.get("app") != f"VTM {options.disp}":
                raise OSError("The Wolf relay profile does not match the display")
            control.width, control.height = int(profile["width"]), int(profile["height"])
            if not all(64 <= v <= 8192 and v % 2 == 0 for v in (control.width, control.height)):
                raise OSError("Invalid Wolf relay dimensions")
            stream = RelayedWolfStream(options, start_remote)
        else:
            if options.rustdesk:
                raise OSError("Run server/setup-desktop.sh --rustdesk on the server to carry Wolf through RustDesk.")
            session = GameStream(profile, direct_host(host), options.disp)
            control.width, control.height = session.width, session.height
            stream = WolfStream(session, receiver(), options.mbit)
        del profile
        frame = stream.read_frame(timeout=10)
        if not control.ready or (frame.width, frame.height) != (control.width, control.height):
            raise OSError("The Wolf session does not match the display")
        return control, stream, frame
    except Exception as exc:
        if stream:
            stream.close()
        control.close()
        if type(exc) in (OSError, TimeoutError) and not exc.errno:
            raise
        # Keep server replies, private keys and the launch query out of logs.
        raise OSError("Wolf negotiation failed. Check the server profile and direct route.") from None
