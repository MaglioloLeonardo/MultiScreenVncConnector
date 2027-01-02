"""VTM registration service. Only the local SSH account's kernel UID is trusted."""
import argparse
import getpass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

ROOT = Path("/etc/vtm-enroll")
WOLF = Path("/etc/vtm-wolf/users")
UNITS = Path("/etc/systemd/system")
SOCKET = "/run/vtm-enroll.sock"
API = "api.tailscale.com"
TAG = "tag:vtm-client"
GATEWAY = ipaddress.IPv4Network("100.64.0.0/10")
NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}")
AUTH = re.compile(r"tskey-auth-[A-Za-z0-9_-]{12,512}")
PROBE = b"VTM:check\n"
REQUEST = b"VTM:enroll\n"
SERVICE = """[Unit]
Description=VTM Tailscale service registration
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I /etc/vtm-enroll/enrollment.py --serve
DynamicUser=yes
LoadCredential=oauth.json:/etc/vtm-enroll/oauth.json
Environment=PATH=/usr/sbin:/usr/bin:/sbin:/bin
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
CapabilityBoundingSet=
RestrictSUIDSGID=yes
LockPersonality=yes
LimitCORE=0
Restart=on-failure
"""
LISTENER = """[Unit]
Description=VTM Tailscale service registration socket

[Socket]
ListenStream=/run/vtm-enroll.sock
SocketMode=0666
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
"""


class RegistrationError(Exception):
    """Fixed diagnostic codes only. Do not copy API response text to the caller."""


def post(path, payload, token=""):
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if token:
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    conn = http.client.HTTPSConnection(API, timeout=7)
    try:
        conn.request("POST", "/api/v2/" + path, body=payload, headers=headers)
        response = conn.getresponse()
        # Never forward OAuth credentials on a redirect.
        if response.status not in (200, 201):
            raise RegistrationError("account" if not token else "policy")
        body = response.read(65537)
        if len(body) > 65536:
            raise RegistrationError("response")
        result = json.loads(body)
        if not isinstance(result, dict):
            raise RegistrationError("response")
        return result
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        raise RegistrationError("network") from None
    finally:
        conn.close()


def access_token(config):
    data = post("oauth/token", urlencode({"grant_type": "client_credentials", "scope": "auth_keys",
                                          "tags": TAG, "client_id": config["id"], "client_secret": config["secret"]}))
    token = data.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~-]{12,2048}", token):
        raise RegistrationError("account")
    return token


def issue(config):
    # No parameter in this payload is taken from the client.
    create = dict(reusable=False, ephemeral=False, preauthorized=False, tags=[TAG])
    payload = dict(capabilities={"devices": {"create": create}}, expirySeconds=600)
    result = post("tailnet/-/keys", json.dumps(payload), access_token(config))
    key = result.get("key")
    if not isinstance(key, str) or not AUTH.fullmatch(key):
        raise RegistrationError("response")
    return key


def address():
    try:
        raw = subprocess.check_output(["/usr/bin/ip", "-o", "-4", "addr", "show", "dev", "tailscale0", "up"],
                                      timeout=3, stderr=subprocess.DEVNULL, text=True)
        ips = {ip for ip in re.findall(r"^\d+:\s+tailscale0\s+inet\s+([0-9.]+)/", raw, re.MULTILINE)
               if ipaddress.IPv4Address(ip) in GATEWAY}
        if len(ips) == 1:
            return ips.pop()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    raise RegistrationError("offline")


def authorize(uid, config):
    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        raise RegistrationError("denied") from None
    if not uid or config["users"].get(name) != uid or not (WOLF / name).is_dir():
        raise RegistrationError("denied")
    return name


def handle(sock, config, last):
    uid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    authorize(uid, config)
    sock.settimeout(2)
    with sock.makefile("rb") as stream:
        action = stream.readline(32)
    if action not in (REQUEST, PROBE):
        raise RegistrationError("request")
    target = address()
    if action == PROBE:
        return b"VTM:ready " + target.encode("ascii") + b"\n"
    if time.monotonic() - last.get(uid, -60) < 30:
        raise RegistrationError("wait")
    last[uid] = time.monotonic()
    key = issue(config)
    return f"VTM:enrolled {target} {key}\n".encode("ascii")


def serve():
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise RegistrationError("socket")
    config = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "oauth.json").read_bytes())
    last = {}
    with socket.socket(fileno=3) as listener:
        while True:
            conn, _ = listener.accept()
            with conn:
                try:
                    reply = handle(conn, config, last)
                except RegistrationError as exc:
                    reply = f"VTM:error {exc}\n".encode("ascii")
                except Exception:
                    reply = b"VTM:error unavailable\n"
                try:
                    conn.sendall(reply)
                except OSError:
                    pass
                finally:
                    del reply


def local(action):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(21)
        sock.connect(SOCKET)
        sock.sendall(action)
        with sock.makefile("rb") as stream:
            return stream.readline(1024)


def write(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        file.write(data)
        tmp = Path(file.name)
    try:
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def systemctl(*args):
    subprocess.run(["/usr/bin/systemctl", *args], check=True, timeout=40)


def install(args):
    if os.getuid() != 0:
        raise RegistrationError("Start setup with sudo.")
    os.umask(0o077)
    ROOT.mkdir(mode=0o711, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_uid or ROOT.stat().st_mode & 0o022:
        raise RegistrationError("Unsafe enrollment directory.")
    ROOT.chmod(0o711)
    users = {}
    for name in args.user:
        if not NAME.fullmatch(name):
            raise RegistrationError("Invalid user name.")
        uid = pwd.getpwnam(name).pw_uid
        users[name] = uid
        authorize(uid, {"users": users})
    if not users:
        raise RegistrationError("Include --user LOGIN for each authorized SSH account.")
    for suffix in ("socket", "service"):
        path = UNITS / ("vtm-enroll." + suffix)
        if path.is_symlink() or (path.exists() and not path.read_text().startswith(
                "[Unit]\nDescription=VTM Tailscale service registration")):
            raise RegistrationError("Unrelated systemd unit already exists.")
    target = address()
    print("Allow only these SSH accounts to register VTM services:", ", ".join(users))
    print("Confirm that tag:vtm-client can reach only this server and the required ports.")
    if input("Type ALLOW to confirm the access rules: ").strip() != "ALLOW":
        raise RegistrationError("Cancelled.")
    credentials = ROOT / "oauth.json"
    if args.reuse:
        if (credentials.is_symlink() or credentials.stat().st_uid or credentials.stat().st_mode & 0o077):
            raise RegistrationError("Unsafe credential file.")
        config = json.loads(credentials.read_bytes())
    else:
        if not sys.stdin.isatty():
            raise RegistrationError("Use a local terminal for the OAuth credentials.")
        config = {"id": getpass.getpass("Tailscale OAuth Client ID (hidden): ").strip(),
                  "secret": getpass.getpass("Tailscale OAuth Client secret (hidden): ").strip()}
    if not config["id"] or not config["secret"].startswith("tskey-client-"):
        raise RegistrationError("Expected an OAuth client credential for Auth Keys write.")
    config["users"] = users
    access_token(config)
    print("OAuth token exchange verified.")
    write(ROOT / "enrollment.py", Path(__file__).read_bytes(), 0o644)
    write(credentials, json.dumps(config).encode("utf-8"), 0o600)
    for suffix, data in (("socket", LISTENER), ("service", SERVICE)):
        write(UNITS / ("vtm-enroll." + suffix), data.encode("utf-8"), 0o644)
    systemctl("daemon-reload")
    systemctl("enable", "--now", "vtm-enroll.socket")
    systemctl("restart", "vtm-enroll.service")
    for name, uid in users.items():
        check = subprocess.run(["/usr/bin/python3", "-I", ROOT / "enrollment.py", "--check"],
                               user=uid, group=pwd.getpwnam(name).pw_gid, extra_groups=[], cwd="/",
                               capture_output=True, timeout=27, check=True)
        if check.stdout.strip() != ("VTM:ready " + target).encode():
            raise RegistrationError("Enrollment check failed for " + name)
        print("Verified local registration access for", name)
    print("Ready. Import a VTM 4.1 connection with tailscale_enroll enabled.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for flag in ("install", "check", "serve", "request"):
        mode.add_argument("--" + flag, action="store_true")
    parser.add_argument("--user", action="append", default=[])
    parser.add_argument("--reuse", action="store_true", help="keep installed OAuth credentials")
    args = parser.parse_args()
    if args.serve:
        serve()
    elif args.install:
        install(args)
    elif args.request and sys.stdout.isatty():
        raise RegistrationError("Use the manager to request enrollment.")
    else:
        reply = local(PROBE if args.check else REQUEST)
        sys.stdout.buffer.write(reply)
        if args.check and not reply.startswith(b"VTM:ready "):
            raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except RegistrationError as exc:
        raise SystemExit(f"VTM enrollment: {exc}") from None
    except (OSError, ValueError, EOFError, KeyError, subprocess.SubprocessError):
        raise SystemExit("VTM enrollment failed. Check the service, local accounts and network.") from None
