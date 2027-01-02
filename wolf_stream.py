"""Wolf GameStream: pinned mutual TLS, native Moonlight transport and HEVC decoding."""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import socket
import os
import queue
import re
import secrets
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree

import updater
from wolf_control import WolfControl

if sys.platform == "win32":
    import system_windows as system
else:
    import system_linux as system

PROGRAM = "vtm-moonlight" + system.EXE
NATIVE = Path(__file__).resolve().parent / "native" / "dist" / PROGRAM
FRAME_LIMIT = 32 * 1024 * 1024
FPS = 60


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


def credentials(profile):
    # Trust only the Wolf certificate delivered through pinned SSH. The
    # network address may be a VPN alias absent from the certificate.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.load_verify_locations(cadata=profile["server_cert"])
    with tempfile.TemporaryDirectory(prefix="vtm-tls-") as work:
        cert = Path(work) / "identity.pem"
        with open(cert, "x", encoding="ascii", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            f.write(profile["cert"] + "\n" + profile["key"] + "\n")
        ctx.load_cert_chain(cert, password=lambda: "")
    return ctx, ssl.PEM_cert_to_DER_cert(profile["server_cert"])


class GameStream:
    def __init__(self, profile, host, disp):
        if not isinstance(profile, dict) or profile.get("version") != 1 or profile.get("app") != f"VTM {disp}":
            raise OSError("The Wolf profile does not match this display")
        self.host = host
        self.title = profile["app"]
        self.port = int(profile["port"])
        self.width, self.height = int(profile["width"]), int(profile["height"])
        if not 0 < self.port <= 65535 or not all(64 <= v <= 8192 and v % 2 == 0
                                               for v in (self.width, self.height)):
            raise OSError("Invalid Wolf port or display dimensions")
        self.ctx, self.pin = credentials(profile)
        self.client = hashlib.sha256(profile["cert"].encode()).hexdigest()[:16]
        self.started = False

    def request(self, action, **params):
        conn = http.client.HTTPSConnection(self.host, self.port, context=self.ctx,
                                           timeout=1 if action == "cancel" else 3)
        try:
            conn.connect()
            if conn.sock.getpeercert(binary_form=True) != self.pin:
                raise OSError("The Wolf host certificate has changed")
            query = urlencode(dict(uniqueid=self.client, uuid=secrets.token_hex(16), **params))
            conn.request("GET", "/" + action + "?" + query, headers={"Connection": "close"})
            resp = conn.getresponse()
            body = resp.read(262145)
            if resp.status != 200 or len(body) > 262144 or b"<!" in body:
                raise OSError("Wolf refused the session request")
            root = ElementTree.fromstring(body)
            if root.tag != "root" or root.get("status_code") != "200":
                raise OSError("Wolf did not authorize this display")
            return root
        finally:
            conn.close()

    def launch(self, mbit):
        info = self.request("serverinfo")
        flags = int(info.findtext("ServerCodecModeSupport", "0"))
        if not flags & 256:
            raise OSError("Wolf has no H.265 encoder")
        apps = self.request("applist")
        ids = [app.findtext("ID", "") for app in apps.findall("App") if app.findtext("AppTitle") == self.title]
        if len(ids) != 1 or not ids[0].isdigit():
            raise OSError("The Wolf app for this display is missing or ambiguous")
        current = info.findtext("currentgame", "0")
        if current not in ("0", ids[0]):
            raise OSError("The Wolf profile is already running another app")
        key, key_id = secrets.token_hex(16), str(secrets.randbits(31))
        mode = f"{self.width}x{self.height}x{FPS}"
        reply = self.request("launch", appid=ids[0], mode=mode, rikey=key, rikeyid=key_id,
                             additionalStates=1, sops=1, surroundAudioInfo=196610,
                             localAudioPlayMode=0, remoteControllersBitmap=0, gcmap=0, corever=1)
        if reply.findtext("gamesession") != "1" and reply.findtext("resume") != "1":
            raise OSError("Wolf could not launch the desktop")
        self.started = True
        url = reply.findtext("sessionUrl0", "")
        if not re.fullmatch(r"rtsp://[a-zA-Z0-9.\[\]:-]+:\d{1,5}/?", url):
            raise OSError("Invalid Wolf RTSP session")
        # Wolf uses a synthetic address in sessionUrl0 to identify clients
        # behind the same NAT. Only the actual host is used to connect.
        items = ["VTM1", self.host, info.findtext("appversion", ""), info.findtext("GfeVersion", ""),
                 url, str(flags), str(self.width), str(self.height), str(FPS), str(mbit * 1000), key, key_id]
        if any(len(s) > 255 or not s.isascii() or not all(32 <= ord(ch) < 127 for ch in s) for s in items):
            raise OSError("Invalid Wolf session metadata")
        return ("\n".join(items) + "\n").encode("ascii")

    def close(self):
        if self.started:
            self.started = False
            try:
                self.request("cancel")
            except (OSError, http.client.HTTPException, ElementTree.ParseError, ValueError):
                pass


class WolfStream:
    """One receiver per viewer, with a single-slot decoded frame queue."""
    encoder = "Moonlight"

    def __init__(self, session, exe, mbit):
        self.session = session
        self.process = None
        self.bytes = 0
        self.frames = queue.Queue(maxsize=1)
        self.job = system.ChildJob()
        try:
            start = session.launch(mbit)
            self.process = proc = subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                   stderr=None if os.getenv("VTM_TEST_WOLF") else subprocess.DEVNULL,
                                                   **system.POPEN)
            self.job.add(proc)
            proc.stdin.write(start)
            proc.stdin.flush()
            threading.Thread(target=self._decode, daemon=True).start()
        except BaseException:
            self.close()
            raise

    def _offer(self, frame):
        try:
            self.frames.get_nowait()
        except queue.Empty:
            pass
        self.frames.put_nowait(frame)

    def _decode(self):
        import av
        proc = self.process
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


def open_wolf(options, host, start_remote, post):
    control = WolfControl(options, start_remote, post)
    stream = None
    try:
        profile = control.connect()
        session = GameStream(profile, direct_host(host), options.disp)
        del profile
        control.width, control.height = session.width, session.height
        stream = WolfStream(session, receiver(), options.mbit)
        frame = stream.read_frame(timeout=10)
        if not control.ready or (frame.width, frame.height) != (session.width, session.height):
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
