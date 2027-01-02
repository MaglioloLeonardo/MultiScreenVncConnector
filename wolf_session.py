"""GameStream negotiation shared by the direct viewer and the Linux SSH relay."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import ssl
import subprocess
import sys
import tempfile
from urllib.parse import urlencode
from xml.etree import ElementTree

FPS = 60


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


def relay():
    """Run as the SSH user. Only a loopback Wolf instance can be relayed."""
    import pwd
    import select

    number, rate = map(int, sys.argv[1:])
    if number not in range(102, 106) or not 1 <= rate <= 100:
        raise ValueError("Invalid relay request")
    folder = Path("/etc/vtm-wolf")
    login = pwd.getpwuid(os.getuid()).pw_name
    profile = json.loads((folder / "users" / login / f"{number}.json").read_bytes())
    if profile.get("ssh_video") is not True or profile["port"] != 47984:
        raise ValueError("Wolf relay is disabled")
    session = GameStream(profile, "127.0.0.1", number)
    proc = None

    def stop(*_):
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        startup = session.launch(rate)
        # Native stdout already contains a length prefix per HEVC frame.
        # Forward it unchanged. Only a keyframe request can travel back.
        proc = subprocess.Popen([folder / "vtm-moonlight"], stdin=subprocess.PIPE,
                                stdout=sys.stdout.buffer, stderr=subprocess.DEVNULL)
        proc.stdin.write(startup)
        proc.stdin.flush()
        while proc.poll() is None:
            if select.select([sys.stdin.buffer], [], [], 0.25)[0]:
                data = os.read(0, 256)
                if not data or b"Q" in data:
                    break
                if b"I" in data:
                    proc.stdin.write(b"I\n")
                    proc.stdin.flush()
    finally:
        if proc:
            try:
                proc.stdin.close()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait()
        session.close()


if __name__ == "__main__":
    try:
        relay()
    except Exception:
        # Never put private credentials, launch URLs or the profile into logs.
        raise SystemExit("Unable to start the local Wolf receiver") from None
