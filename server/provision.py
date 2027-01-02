"""Install a private Wolf gateway to explicitly selected shared X11 displays."""
import argparse
import datetime as dt
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

HERE = Path(__file__).resolve().parent
ROOT = Path("/etc/vtm-wolf")
UNITS = Path("/etc/systemd/system")
X11 = Path("/tmp/.X11-unix")
SNAP = Path("/var/snap/docker/common/vtm-wolf")
PORT = 47984
COOKIE_TYPE = b"MIT-MAGIC-COOKIE-1"


def local_address(value):
    ip = ipaddress.IPv4Address(value)
    networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8")
    if not any(ip in ipaddress.IPv4Network(network) for network in networks):
        raise ValueError("Choose one local LAN, VPN or loopback IPv4 address")
    return str(ip)


TAILNET = ipaddress.IPv4Network("100.64.0.0/10")


def tail_address():
    """Only trust an IPv4 address assigned to the local Tailscale interface."""
    try:
        result = subprocess.run(["ip", "-o", "-4", "addr", "show", "dev", "tailscale0", "up"],
                                capture_output=True, text=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    found = set()
    for line in result.stdout.splitlines():
        match = re.match(r"^\d+:\s+tailscale0\s+inet\s+([0-9.]+)/", line)
        if match:
            addr = ipaddress.IPv4Address(match[1])
            if addr in TAILNET:
                found.add(str(addr))
    return found.pop() if len(found) == 1 else ""


def dimensions(width, height):
    size = int(width), int(height)
    if any(v < 64 or v > 8192 or v % 2 for v in size):
        raise ValueError("The X11 screen needs even dimensions between 64 and 8192")
    return size


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--refresh-tailnet", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--tailscale", action="store_true",
                        help="native video on tailscale0 plus a private SSH relay for RustDesk")
    parser.add_argument("--rustdesk", action="store_true",
                        help="keep Wolf on loopback and send the encoded frames over the RustDesk SSH tunnel")
    parser.add_argument("--autostart", action="store_true",
                        help="systemd waits for all four existing X11 desktops and renews access at boot")
    parser.add_argument("--check", action="store_true", help="check the installed gateway")
    parser.add_argument("--plan", action="store_true", help="verify X11 sockets and cookie records without installing")
    parser.add_argument("--all-displays", metavar="XAUTHORITY",
                        help="map all manager screens 102–105 to existing X11 displays :2–:5")
    parser.add_argument("--bind", type=local_address, help="local LAN/VPN address, default 127.0.0.1")
    parser.add_argument("--user", action="append", default=[], help="SSH login authorized for ALL listed displays")
    parser.add_argument("--display", action="append", default=[], metavar="102[@2]=/path/to/Xauthority")
    parser.add_argument("--xvfb", action="append", default=[], metavar="102=1920x1080")
    parser.add_argument("--docker-snap", action="store_true", help="use Docker Snap's shared directory and X11 relays")
    parser.add_argument("--gpu", choices=["vaapi", "nvidia"], help="expose the first DRM render node to Wolf")
    parser.add_argument("--rotate", action="store_true", help="replace all Wolf TLS identities")
    args = parser.parse_args(argv)
    if args.check or args.resume or args.refresh_tailnet:
        if sum(bool(value) for value in vars(args).values()) != 1:
            parser.error("Use maintenance actions without additional options")
        return args
    if args.autostart and not args.all_displays:
        parser.error("--autostart requires --all-displays and the desktop owner as the first --user")
    args.bind = args.bind or "127.0.0.1"
    if args.tailscale:
        if args.rustdesk or args.bind != "127.0.0.1":
            parser.error("--tailscale selects its own address and already includes the RustDesk relay")
        args.rustdesk = True
    if args.rustdesk and args.bind != "127.0.0.1":
        parser.error("--rustdesk requires a loopback-only Wolf server. Omit --bind.")
    if args.all_displays is not None:
        if args.display or args.xvfb:
            parser.error("--all-displays cannot be combined with --display or --xvfb")
        args.display = [f"{100+n}@{n}={args.all_displays}" for n in range(2, 6)]
    if args.plan and args.xvfb:
        parser.error("--plan is for running displays only")
    if not args.user or not (args.display or args.xvfb):
        parser.error("specify --user and --all-displays, --display or --xvfb")
    args.logins = {}
    for login in args.user:
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,63}", login):
            parser.error("invalid SSH login")
        try:
            account = pwd.getpwnam(login)
        except KeyError:
            parser.error(f"unknown SSH login {login}")
        if account.pw_name != login or not account.pw_uid or account.pw_uid in args.logins.values():
            parser.error("use distinct non-root SSH accounts")
        args.logins[login] = account.pw_uid
    args.screens = {}
    args.x11 = {}  # Logical screen -> actual local X11 display number, as canonical decimal text.
    for managed, specs in ((False, args.display), (True, args.xvfb)):
        for spec in specs:
            target, _, value = spec.partition("=")
            number, separator, actual = target.partition("@")
            if number not in ("102", "103", "104", "105") or number in args.screens:
                parser.error("specify each manager screen once, from 102 through 105")
            if not separator:
                actual = number
            elif managed or not re.fullmatch(r"0|[1-9][0-9]{0,4}", actual) or int(actual) > 65535:
                parser.error("only --display accepts @ followed by an X11 number from 0 to 65535")
            if actual in args.x11.values():
                parser.error(f"X11 display :{actual} is already assigned")
            args.x11[number] = actual
            if managed:
                if not re.fullmatch(r"[0-9]{2,4}x[0-9]{2,4}", value):
                    parser.error("expected --xvfb 102=1920x1080")
                args.screens[number] = dimensions(*value.split("x"))
            else:
                path = Path(value)
                if not path.is_absolute() or not path.is_file():
                    parser.error("expected --display 102=/absolute/path/to/Xauthority")
                args.screens[number] = path
    return args


def identity(name):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1825))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                              serialization.NoEncryption()).decode())


def write(path, data, reader=None):
    """Only create new files in a private staging directory. Never follow old exports."""
    with path.open("xb") as file:
        os.fchmod(file.fileno(), 0o400)
        file.write(data.encode() if isinstance(data, str) else data)
    if reader is not None:
        subprocess.run(["setfacl", "-m", f"u:{reader}:r--", path], check=True)


def authority(number, cookie, container=False):
    # The container has its own hostname. FamilyWild still selects one display.
    family = 65535 if container else 256
    fields = (b"" if container else socket.gethostname().encode(), number.encode(), COOKIE_TYPE, cookie)
    return struct.pack(">H", family) + b"".join(struct.pack(">H", len(v)) + v for v in fields)


def read_cookie(number, path, owner=None):
    kwargs = {}
    if owner is not None:
        # Never read a user-controlled file as root on boot.
        account = pwd.getpwuid(owner)
        kwargs.update(user=owner, group=account.pw_gid, extra_groups=[], cwd="/")
    result = subprocess.run(["xauth", "-i", "-f", path, "nlist", ":" + number],
                            capture_output=True, check=True, text=True, timeout=5, **kwargs)
    for line in result.stdout.splitlines():
        # xauth's numeric output is a hex dump of one length-prefixed Xauth record.
        data = bytes.fromhex(line)
        if data[:2] not in (b"\x01\x00", b"\xff\xff"):
            continue
        data = data[2:]
        fields = []
        for _ in range(4):
            size = int.from_bytes(data[:2], "big")
            fields.append(data[2:2 + size])
            data = data[2 + size:]
        if fields[1:3] == [number.encode(), COOKIE_TYPE] and len(fields[3]) == 16 and not data:
            return fields[3]
    raise ValueError(f"No local MIT-MAGIC-COOKIE-1 for :{number} in {path}")


def xvfb(number, size, uid):
    """Start an explicitly requested new X server, never replace an existing session."""
    service = UNITS / f"vtm-xvfb-{number}.service"
    display = X11 / f"X{number}"
    auth = ROOT / "xvfb" / number
    width, height = size
    unit = f"""[Unit]
Description=VTM shared X11 display :{number}
After=systemd-tmpfiles-setup.service

[Service]
User={uid}
ExecStart=/usr/bin/Xvfb :{number} -screen 0 {width}x{height}x24 -nolisten tcp -noreset -auth {auth}
NoNewPrivileges=yes
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""
    auth.parent.mkdir(mode=0o711, exist_ok=True)
    auth.parent.chmod(0o711)
    if service.exists():
        if service.read_text() != unit or not auth.is_file():
            raise ValueError(f"Existing {service} differs. Stop and retire that session explicitly first.")
        cookie = read_cookie(number, auth)
    else:
        if display.exists() or (X11.parent / f".X{number}-lock").exists():
            raise ValueError(f":{number} is in use, specify --display instead")
        cookie = secrets.token_bytes(16)
        write(auth, authority(number, cookie), uid)
        write(service, unit)
        service.chmod(0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", service.name], check=True)
    for _ in range(100):
        if display.is_socket():
            return cookie
        time.sleep(0.1)
    raise RuntimeError(f"Xvfb did not start. Check journalctl -u {service.name}")


def inspect_display(number, auth, uid):
    # Do not connect a privileged X client to a user's X server.
    nobody = pwd.getpwnam("nobody")
    kwargs = dict(user=nobody.pw_uid, group=nobody.pw_gid, extra_groups=[], capture_output=True,
                  text=True, timeout=8, cwd="/")
    env = {"DISPLAY": ":" + number, "LC_ALL": "C", "XAUTHORITY": "/dev/null"}
    if subprocess.run(["/usr/bin/xdpyinfo"], env=env, **kwargs).returncode == 0:
        raise ValueError(f":{number} allows unauthenticated access. Enable X11 access control first.")
    # Feed only this display's cookie to the authorized account, without an on-disk grant.
    account = pwd.getpwuid(uid)
    kwargs.update(user=uid, group=account.pw_gid)
    with tempfile.TemporaryFile() as cookie:
        cookie.write(auth)
        cookie.seek(0)
        os.fchown(cookie.fileno(), uid, account.pw_gid)
        env["XAUTHORITY"] = f"/proc/self/fd/{cookie.fileno()}"
        info = subprocess.run(["/usr/bin/xdpyinfo"], pass_fds=(cookie.fileno(),), env=env, **kwargs)
    match = re.search(r"dimensions:\s+(\d+)x(\d+) pixels", info.stdout)
    if info.returncode or not match:
        raise ValueError(f"Cannot access :{number} with the selected Xauthority cookie")
    for extension in ("XInputExtension", "XTEST"):
        if extension not in info.stdout:
            raise ValueError(f":{number} lacks {extension}")
    return dimensions(*match.groups())


def configuration(host_id, clients, displays):
    lines = ['hostname = "VTM Wolf"', f'uuid = "{host_id}"', 'config_version = 7']
    for uid, number, cert in clients:
        lines.extend(("", "[[paired_clients]]", f"client_cert = {json.dumps(cert)}",
                      f'app_state_folder = "vtm/{uid}/{number}"'))
    lines.extend(("", "[[profiles]]", 'id = "moonlight-profile-id"'))
    for number, actual in displays.items():
        lines.extend(("", "[[profiles.apps]]", f'title = "VTM {number}"',
                      "start_virtual_compositor = false", "start_audio_server = false",
                      "[profiles.apps.runner]", 'type = "process"', 'run_cmd = "/usr/bin/sleep infinity"',
                      "[profiles.apps.video]",
                      f'source = "ximagesrc display-name=:{actual} use-damage=false show-pointer=false '
                      'remote=true ! video/x-raw,framerate={fps}/1 ! queue max-size-buffers=1 leaky=downstream"'))
    return "\n".join(lines) + "\n\n" + (HERE / "stream.toml").read_text()


def compose(address, gpu, snap=False, autostart=False, tail_ip=""):
    template = (HERE / "compose.yaml").read_text().replace("127.0.0.1:", address + ":")
    if tail_ip:
        if address != "127.0.0.1" or ipaddress.IPv4Address(tail_ip) not in TAILNET:
            raise ValueError("Invalid Tailscale binding")
        ports = [line for line in template.splitlines() if line.startswith('      - "127.0.0.1:')]
        if len(ports) != 5:
            raise ValueError("Unexpected Wolf Compose port configuration")
        template += "".join(line.replace("127.0.0.1:", tail_ip + ":") + "\n" for line in ports)
    if autostart:
        # Docker must not revive the old X11 credentials before the readiness check.
        template = template.replace("restart: unless-stopped", "restart: on-failure")
    if snap:
        # Docker Snap must first enter the container's docker-default
        # AppArmor profile. Setting NNP in runc can prevent that transition.
        # Apply it at the very first executable inside the container, before
        # the shell reads any settings or starts Wolf. Fail closed on drift.
        block = "    security_opt:\n      - no-new-privileges:true\n"
        entry = "    entrypoint:\n      - /bin/bash\n"
        if template.count(block) != 1 or template.count(entry) != 1:
            raise ValueError("Unexpected Wolf Compose security or entrypoint configuration")
        template = template.replace(block, "").replace(
            entry, "    entrypoint:\n      - /run/vtm-config/no-new-privs\n      - /bin/bash\n")
        template = template.replace("/etc/vtm-wolf/cfg:", f"{SNAP}/cfg:")
        template = template.replace("/tmp/.X11-unix:", f"{SNAP}/x11:", 1)
    if gpu:
        template += "    devices:\n      - /dev/dri/renderD128:/dev/dri/renderD128\n"
    if gpu == "nvidia":
        template = template.replace("    environment:\n", "    gpus: all\n    environment:\n"
                                    "      NVIDIA_DRIVER_CAPABILITIES: compute,video,utility\n")
    return template


def build(stage, args, cookies, sizes, previous):
    tail_ip = tail_address() if args.tailscale else ""
    if args.tailscale and not tail_ip:
        print("Tailscale is offline. Starting the SSH backup only. Sign in with sudo tailscale up.")
    cfg = stage / "cfg"
    cfg.mkdir(mode=0o700)
    users = stage / "users"
    users.mkdir()
    users.chmod(0o711)
    if previous:
        host_id = previous["id"]
        server_cert, key = [(ROOT / "cfg" / name).read_text() for name in ("cert.pem", "key.pem")]
    else:
        host_id = str(uuid.uuid4())
        server_cert, key = identity("VTM Wolf")
    write(cfg / "cert.pem", server_cert)
    write(cfg / "key.pem", key)
    write(cfg / "Xauthority", b"".join(authority(args.x11[n], v, True) for n, v in cookies.items()))
    access = b"".join(authority(args.x11[n], v) for n, v in cookies.items())
    clients = []
    for login, uid in args.logins.items():
        folder = users / login
        folder.mkdir(mode=0o700)
        subprocess.run(["setfacl", "-m", f"u:{uid}:r-x", folder], check=True)
        write(folder / "Xauthority", access, uid)
        for number, (width, height) in sizes.items():
            filename = number + ".json"
            if previous and previous["logins"].get(login) == uid and number in previous["sizes"]:
                old = json.loads((ROOT / "users" / login / filename).read_text())
                cert, key = old["cert"], old["key"]
            else:
                cert, key = identity(f"VTM {uid} {number}")
            clients.append((uid, number, cert))
            profile = dict(version=1, app="VTM " + number, x11=int(args.x11[number]),
                           port=PORT, width=width, height=height,
                           cert=cert, key=key, server_cert=server_cert)
            if args.rustdesk:
                profile["ssh_video"] = True
            if tail_ip:
                profile["tailscale_ip"] = tail_ip
            write(folder / filename, json.dumps(profile) + "\n", uid)
    write(cfg / "config.toml", configuration(host_id, clients, args.x11))
    write(stage / "compose.yaml", compose(args.bind, args.gpu, args.docker_snap, args.autostart, tail_ip))
    state = dict(id=host_id, bind=args.bind, logins=args.logins, sizes=sizes, x11=args.x11)
    if args.rustdesk:
        state["ssh_video"] = True
    if args.tailscale:
        state.update(tailscale=True, tailscale_ip=tail_ip)
    if args.autostart:
        state["boot"] = dict(authority=args.all_displays, gpu=args.gpu, owner=args.user[0])
    if args.docker_snap:
        state["snap"] = True
    write(stage / "state.json", json.dumps(state))
    return state


def snap_directory():
    """Only make files needed by Wolf visible to Docker Snap."""
    if not SNAP.parent.is_dir():
        raise ValueError(f"{SNAP.parent} is missing. Check the Docker Snap installation.")
    for path in (SNAP, SNAP / "x11"):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or path.stat().st_uid or path.stat().st_mode & 0o077:
            raise ValueError(f"{path} must be a private root directory")


def relay_units():
    # Docker Snap uses a private /tmp. Relay just the selected UNIX sockets.
    # X11 authentication is still enforced by the original server.
    proxy = Path("/lib/systemd/systemd-socket-proxyd")
    if not proxy.is_file():
        raise ValueError("Docker Snap needs systemd-socket-proxyd")
    return {"socket": f"""[Unit]
Description=VTM Wolf X11 socket :%i
[Socket]
ListenStream={SNAP}/x11/X%i
SocketMode=0600
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
""", "service": f"""[Unit]
Description=VTM Wolf X11 relay :%i
[Service]
User=nobody
ExecStart={proxy} /tmp/.X11-unix/X%i
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
RestrictAddressFamilies=AF_UNIX
"""}


def snap_guard():
    """Build once during installation. Boots use the protected, static copy."""
    target = ROOT / "no-new-privs"
    if HERE == ROOT / "boot":
        if not target.is_file() or target.is_symlink() or target.stat().st_uid or target.stat().st_mode & 0o022:
            raise RuntimeError("Reinstall the Docker Snap NoNewPrivs launcher")
        return
    if not Path("/usr/bin/cc").is_file():
        raise RuntimeError("Docker Snap setup needs a C compiler. Install build-essential on Ubuntu.")
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        path = Path(temp) / target.name
        subprocess.run(["/usr/bin/cc", "-static", "-Os", "-s", "-x", "c", "-", "-o", path],
                       cwd="/", env={"PATH": "/usr/bin:/bin", "TMPDIR": temp},
                       input=(HERE / "no-new-privs.c").read_bytes(), check=True, timeout=30)
        path.chmod(0o500)
        path.replace(target)


def snap_config(state):
    snap_directory()
    for extension, content in relay_units().items():
        unit = UNITS / ("vtm-wolf-x11@." + extension)
        if unit.exists():
            if unit.is_symlink() or unit.read_text() != content:
                raise ValueError(f"Existing {unit} differs")
        else:
            write(unit, content)
            unit.chmod(0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    desired = set(displays(state).values())
    for actual in sorted(desired):
        subprocess.run(["systemctl", "enable", "--now", f"vtm-wolf-x11@{actual}.socket"], check=True)
    for path in (SNAP / "x11").glob("X*"):
        number = path.name[1:]
        if re.fullmatch("[0-9]+", number) and number not in desired and path.is_socket():
            subprocess.run(["systemctl", "disable", "--now", f"vtm-wolf-x11@{number}.socket"], check=True)
            subprocess.run(["systemctl", "stop", f"vtm-wolf-x11@{number}.service"], check=True)
    # Copy only the server-side data. Never expose the per-login keys.
    cfg = SNAP / "cfg"
    cfg.mkdir(mode=0o700, exist_ok=True)
    if cfg.is_symlink() or cfg.stat().st_uid or cfg.stat().st_mode & 0o077:
        raise ValueError(f"{cfg} must be a private root directory")
    with tempfile.TemporaryDirectory(dir=SNAP) as temp:
        guard = Path(temp) / "no-new-privs"
        write(guard, (ROOT / guard.name).read_bytes())
        guard.chmod(0o500)
        guard.replace(cfg / guard.name)
        for name in ("config.toml", "Xauthority", "cert.pem", "key.pem"):
            path = Path(temp) / name
            write(path, (ROOT / "cfg" / name).read_bytes())
            path.replace(cfg / name)


def docker(root, *args, **kwargs):
    path = root / "compose.yaml"
    data = path.read_bytes()
    if str(SNAP).encode() in data:
        # The confined Compose process cannot open /etc/vtm-wolf.
        snap_directory()
        path = "-"
        kwargs.update(input=data, cwd=SNAP)
    return subprocess.run(["docker", "compose", "-f", path, *args], check=True, **kwargs)


def request(address, profile, endpoint, expect_denied=False):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.load_verify_locations(cadata=profile["server_cert"])
    with tempfile.TemporaryDirectory() as path:
        pem = Path(path) / "client.pem"
        write(pem, profile["cert"] + profile["key"])
        context.load_cert_chain(pem)
    connection = http.client.HTTPSConnection(address, PORT, context=context, timeout=4)
    try:
        connection.connect()
        if connection.sock.getpeercert(binary_form=True) != ssl.PEM_cert_to_DER_cert(profile["server_cert"]):
            raise ValueError("Wolf presented the wrong server certificate")
        connection.request("GET", "/" + endpoint)
        reply = connection.getresponse()
        if expect_denied:
            if reply.status != 401:
                raise RuntimeError("Wolf did not reject an unpaired client")
            return
        if reply.status != 200:
            raise RuntimeError(f"Wolf {endpoint} returned {reply.status}")
        xml = ET.fromstring(reply.read(65536))
        if xml.get("status_code") != "200":
            raise RuntimeError(f"Wolf rejected {endpoint}")
        return xml
    finally:
        connection.close()


def displays(state):
    # Early installations only support identical manager and X11 numbers.
    return state.get("x11", {n: n for n in state["sizes"]})


def check(state):
    address = state["bind"]
    tail_ip = state.get("tailscale_ip", "")
    if state.get("tailscale"):
        if tail_ip and tail_ip != tail_address():
            raise ValueError("Wolf needs to refresh its Tailscale address")
        print(f"Wolf on Tailscale {tail_ip} with SSH backup" if tail_ip else "Tailscale offline, SSH backup only")
    expected = {"VTM " + number for number in state["sizes"]}
    for login, uid in state["logins"].items():
        account = pwd.getpwnam(login)
        if account.pw_uid != uid:
            raise ValueError(f"{login} changed UID. Reinstall and rotate credentials.")
        folder = ROOT / "users" / login
        # Probe the same files the SSH helper opens under the assigned login.
        files = [folder / "Xauthority"] + [folder / f"{number}.json" for number in state["sizes"]]
        for path in files:
            access = subprocess.run(["/usr/bin/test", "-r", path, "-a", "!", "-w", path],
                                    user=uid, group=account.pw_gid, extra_groups=[], cwd="/")
            if access.returncode:
                raise ValueError(f"Expected read-only access for {login} to {path}")
        for number, (width, height) in state["sizes"].items():
            profile = json.loads((folder / f"{number}.json").read_text())
            if (profile["app"], profile["port"], profile["width"], profile["height"],
                    profile.get("x11", int(number))) != (
                    "VTM " + number, PORT, width, height, int(displays(state)[number])):
                raise ValueError(f"Wrong Wolf profile for {login} :{number}")
            if profile.get("ssh_video", False) != state.get("ssh_video", False):
                raise ValueError(f"Wrong Wolf relay setting for {login} :{number}")
            if profile.get("tailscale_ip", "") != tail_ip:
                raise ValueError(f"Wrong Tailscale profile for {login} :{number}")
            if tail_ip:
                request(tail_ip, profile, "applist")
            listing = request(address, profile, "applist")
            if {e.text for e in listing.findall("./App/AppTitle")} != expected:
                raise RuntimeError("Unexpected Wolf apps")
            info = request(address, profile, "serverinfo")
            if int(info.findtext("ServerCodecModeSupport", "0")) & 257 != 257:
                raise RuntimeError("Wolf is missing H.264 or HEVC support")
            if info.findtext("PairStatus") != "1":
                raise RuntimeError(f"Wolf did not recognize {login} :{number}")
            print(f"Verified mutual TLS, apps and codecs for {login} :{number}")
    cert, key = identity("Unpaired test client")
    request(address, dict(cert=cert, key=key, server_cert=(ROOT / "cfg/cert.pem").read_text()),
            "applist", expect_denied=True)
    print("Verified that Wolf rejects an unpaired certificate")
    prefix = ("/run/vtm-config/no-new-privs",) if state.get("snap") else ()
    if prefix:
        docker(ROOT, "exec", "-T", "wolf", *prefix, "grep", "-Eq",
               "^NoNewPrivs:[[:space:]]+1$", "/proc/1/status", timeout=10)
        print("Verified NoNewPrivs on the Wolf supervisor")
    for number, actual in displays(state).items():
        auth = authority(actual, read_cookie(actual, ROOT / "cfg/Xauthority"))
        size = inspect_display(actual, auth, next(iter(state["logins"].values())))
        if size != tuple(state["sizes"][number]):
            raise RuntimeError(f"Display :{actual} changed size. Run the installer again.")
        docker(ROOT, "exec", "-T", "wolf", *prefix, "gst-launch-1.0", "-q", "ximagesrc",
               f"display-name=:{actual}", "use-damage=false", "show-pointer=false", "remote=true",
               "num-buffers=1", "!", "videoconvertscale", "!", "video/x-raw,format=I420", "!",
               "x265enc", "tune=zerolatency", "speed-preset=ultrafast", "option-string=pools=2",
               "!", "fakesink", timeout=30)
        print(f"Captured and encoded X11 :{actual} for VTM {number} from inside Wolf")


def plan(args):
    """Check all four mappings without connecting to a display or copying a credential."""
    missing = []
    for number, path in args.screens.items():
        actual = args.x11[number]
        try:
            if not (X11 / ("X" + actual)).is_socket():
                raise ValueError(f"No X11 socket for :{actual}")
            read_cookie(actual, path)
        except (ValueError, subprocess.SubprocessError) as exc:
            missing.append(f"VTM {number} → :{actual}: {exc}")
        else:
            print(f"VTM {number} (port {5900 + int(number)}) → X11 :{actual}   socket and cookie present")
    if missing:
        raise ValueError("\n".join(missing))
    print("Plan only. Installation also tests access, video, input extensions and each login.")


BOOT_UNIT = "vtm-wolf-desktops.service"


def boot_unit(snap, tailscale=False):
    engine = "snap.docker.dockerd.service" if snap else "docker.service"
    vpn = " tailscaled.service" if tailscale else ""
    return f"""[Unit]
Description=Wolf for the four VTM desktops
Wants=network-online.target {engine}{vpn}
After=network-online.target {engine}{vpn} vnc-multidisplay.service
After=vnc@2.service vnc@3.service vnc@4.service vnc@5.service
PartOf={engine}
StartLimitIntervalSec=0

[Service]
Type=oneshot
RemainAfterExit=yes
UMask=0077
Environment=PATH=/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
ExecStart=/usr/bin/python3 -I -u {ROOT}/boot/provision.py --resume
TimeoutStartSec=5min
Restart=on-failure
RestartSec=10s

[Install]
WantedBy=multi-user.target
"""


TAIL_TIMER = "vtm-wolf-tailnet.timer"


def tail_units():
    # A late login must not block loopback video or require another setup.
    return [
        (UNITS, "vtm-wolf-tailnet.service", f"""[Unit]
Description=Refresh the VTM Wolf Tailscale address
After={BOOT_UNIT}

[Service]
Type=oneshot
UMask=0077
Environment=PATH=/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
ExecStart=/usr/bin/python3 -I -u {ROOT}/boot/provision.py --refresh-tailnet
TimeoutStartSec=5min
"""),
        (UNITS, TAIL_TIMER, """[Unit]
Description=Refresh the VTM Wolf Tailscale address

[Timer]
OnActiveSec=45s
OnUnitInactiveSec=45s
AccuracySec=5s

[Install]
WantedBy=timers.target
""")]


def enable_boot(snap, tailscale=False):
    # The service never executes a program from a user-writable directory.
    boot = ROOT / "boot"
    boot.mkdir(mode=0o700, exist_ok=True)
    if boot.is_symlink() or boot.stat().st_uid or boot.stat().st_mode & 0o077:
        raise ValueError(f"{boot} must be a private root directory")
    for root, name, data in [(boot, f, (HERE / f).read_bytes())
                            for f in ("provision.py", "stream.toml", "compose.yaml")] + [
            (UNITS, BOOT_UNIT, boot_unit(snap, tailscale))] + (tail_units() if tailscale else []):
        target = root / name
        header = "Wolf for the four VTM desktops" if name == BOOT_UNIT else "Refresh the VTM Wolf Tailscale address"
        if root == UNITS and (target.is_symlink() or
                              (target.exists() and not target.read_text().startswith(f"[Unit]\nDescription={header}\n"))):
            raise ValueError(f"Unrelated service already exists at {target}")
        with tempfile.TemporaryDirectory(dir=root) as temp:
            path = Path(temp) / name
            write(path, data)
            if root == UNITS:
                path.chmod(0o644)
            path.replace(target)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", BOOT_UNIT], check=True)
    if tailscale:
        subprocess.run(["systemctl", "enable", "--now", TAIL_TIMER], check=True)
    print(f"Enabled {BOOT_UNIT} for future boots. Wolf is already running.")


def boot_options(state):
    boot = state["boot"]
    owner = boot["owner"]
    flags = ["--autostart", "--all-displays", boot["authority"], "--bind", state["bind"]]
    for name in [owner] + [n for n in state["logins"] if n != owner]:
        flags.extend(["--user", name])
    if boot["gpu"]:
        flags.extend(["--gpu", boot["gpu"]])
    if state.get("snap"):
        flags.append("--docker-snap")
    if state.get("tailscale"):
        flags.append("--tailscale")
    elif state.get("ssh_video"):
        flags.append("--rustdesk")
    args = options(flags)
    if args.logins != state["logins"] or args.x11 != displays(state):
        raise ValueError("An account or mapping changed. Reconfigure Wolf manually.")
    return args


def desktop_snapshot(args):
    owner = args.logins[args.user[0]]
    cookies, sizes = {}, {}
    for number, source in args.screens.items():
        actual = args.x11[number]
        path = X11 / f"X{actual}"
        if not path.is_socket() or path.stat().st_uid != owner:
            raise ValueError(f"Waiting for X11 :{actual} owned by {args.user[0]}")
        cookie = read_cookie(actual, source, owner)
        sizes[number] = inspect_display(actual, authority(actual, cookie), owner)
        cookies[number] = cookie
    return cookies, sizes


def ready_desktops(args):
    # An old socket or a stale .Xauthority entry is not proof of readiness.
    # Require two successful authenticated probes of the same four desktops.
    last = None
    for attempt in range(10):
        if attempt:
            time.sleep(2)
        try:
            current = desktop_snapshot(args)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            last = None
            print(f"Waiting for the desktop group. {exc}", flush=True)
            continue
        if current == last:
            print("All four X11 desktops are ready and stable.", flush=True)
            return current
        last = current
    raise RuntimeError("The four X11 displays are not ready yet. Wolf has not been started.")


RECEIVER_SHA = "bcaa7be610fdc11af3b7af42947b80aa50c4c1605c0d0ec09e9fbd7c352f87c5"


def install_relay(owner):
    """Use the exact Linux x64 receiver included in the server release."""
    if HERE == ROOT / "boot":
        # No network requests or user-controlled executables at boot.
        if (not (ROOT / "relay.py").is_file() or
                hashlib.sha256((ROOT / "vtm-moonlight").read_bytes()).hexdigest() != RECEIVER_SHA):
            raise RuntimeError("Reinstall the Wolf relay from the server release")
        return
    import platform
    if platform.machine() not in ("x86_64", "amd64"):
        raise ValueError("The bundled Wolf relay requires an x86-64 Linux server")
    for path in (HERE / "vtm-moonlight-linux-x64", HERE.parent / "native/dist/vtm-moonlight",
                 ROOT / "vtm-moonlight"):
        if path.is_file() and path.stat().st_size <= 8 * 1024 * 1024:
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() == RECEIVER_SHA:
                break
    else:
        raise RuntimeError("Use the complete vtm-wolf-server release archive with its verified Linux receiver")
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        for name, payload, mode in (("vtm-moonlight", data, 0o555),
                                    ("relay.py", (HERE.parent / "wolf_session.py").read_bytes(), 0o444)):
            path = Path(temp) / name
            write(path, payload)
            path.chmod(mode)
            path.replace(ROOT / name)
    account = pwd.getpwuid(owner)
    subprocess.run([ROOT / "vtm-moonlight", "--check"], cwd="/", user=owner, group=account.pw_gid,
                   extra_groups=[], check=True, timeout=8)


def install(args, previous):
    for tool in ("xauth", "xdpyinfo", "setfacl", "docker"):
        if not shutil.which(tool):
            raise RuntimeError(f"Install {tool} first. See server/README.md")
    if not shutil.which("xclip"):
        print("Clipboard sync needs xclip. Video and input remain available.")
    if not shutil.which("ffmpeg"):
        print("The VNC video fallback needs FFmpeg.")
    if args.rustdesk:
        install_relay(args.logins[args.user[0]])
    if args.docker_snap:
        snap_directory()
        relay_units()
        snap_guard()
    if args.xvfb and not shutil.which("Xvfb"):
        raise RuntimeError("Install xvfb first")
    if args.gpu and not Path("/dev/dri/renderD128").is_char_device():
        raise RuntimeError("No /dev/dri/renderD128. Omit --gpu to use software encoding.")
    print("Every listed login will have full access to every listed X11 display.")
    subprocess.run(["docker", "compose", "version"], check=True)
    if args.autostart:
        cookies, sizes = ready_desktops(args)
    else:
        cookies = {}
        sizes = {}
        for number, source in args.screens.items():
            actual = args.x11[number]
            cookie = (read_cookie(actual, source) if isinstance(source, Path)
                      else xvfb(actual, source, args.logins[args.user[0]]))
            cookies[number] = cookie
            sizes[number] = inspect_display(actual, authority(actual, cookie), args.logins[args.user[0]])
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        stage = Path(temp)
        state = build(stage, args, cookies, sizes, None if args.rotate else previous)
        docker(stage, "config", "--quiet")
        docker(stage, "pull", "--policy", "missing")
        activate(stage, state, previous, args.rotate)


def start(state):
    if state.get("snap"):
        snap_config(state)
    try:
        docker(ROOT, "up", "-d", "--force-recreate")
        # Docker's TCP proxy may accept connections before Wolf is listening.
        login, number = next(iter(state["logins"])), next(iter(state["sizes"]))
        profile = json.loads((ROOT / "users" / login / f"{number}.json").read_text())
        for _ in range(90):
            try:
                request(state["bind"], profile, "applist")
                break
            except (OSError, http.client.HTTPException):
                time.sleep(0.5)
        else:
            raise RuntimeError("Wolf HTTPS did not start")
        check(state)
    except BaseException:
        docker(ROOT, "stop")
        raise


def activate(stage, state, previous, rotate):
    # Never reactivate removed accounts, screens, bindings or retired keys.
    restore = (previous and not rotate and previous["bind"] == state["bind"]
               and (not previous.get("tailscale_ip") or previous["tailscale_ip"] == state.get("tailscale_ip"))
               and previous["logins"].items() <= state["logins"].items()
               and displays(previous).items() <= displays(state).items())
    running = restore and docker(ROOT, "ps", "-q", "--status", "running", "wolf",
                                 stdout=subprocess.PIPE).stdout.strip()
    if previous:
        docker(ROOT, "down")
    names = ("cfg", "users", "compose.yaml", "state.json")
    try:
        for name in names:
            if (ROOT / name).exists():
                (ROOT / name).rename(stage / ("old-" + name))
            (stage / name).rename(ROOT / name)
        start(state)
    except BaseException:
        if restore:
            for name in names:
                old = stage / ("old-" + name)
                if old.exists():
                    if (ROOT / name).exists():
                        (ROOT / name).rename(stage / name)
                    old.rename(ROOT / name)
            print("Installation failed. Restored the previous Wolf configuration.")
            if running:
                start(previous)
                print("The previous Wolf service is running again.")
        else:
            if state.get("snap"):
                print("Installation failed. Inspect sudo cat /etc/vtm-wolf/compose.yaml | "
                      "sudo docker compose -f - logs --tail 80 wolf")
            else:
                print("Installation failed. Inspect sudo docker compose -f /etc/vtm-wolf/compose.yaml logs wolf")
        raise


def main():
    args = options()
    if args.plan:
        plan(args)
        return
    if os.geteuid() != 0:
        raise SystemExit("Run this installer as root on the intended Linux server")
    os.umask(0o077)
    if args.check and not (ROOT / "state.json").is_file():
        raise ValueError("VTM Wolf has not been installed. As the desktop owner, run "
                         "bash server/setup-desktop.sh --tailscale --autostart and include every --user LOGIN.")
    ROOT.mkdir(mode=0o700, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_uid != 0 or ROOT.stat().st_mode & 0o022:
        raise ValueError(f"{ROOT} must be a root-owned, protected directory")
    ROOT.chmod(0o711)
    with (ROOT / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = ROOT / "state.json"
        previous = json.loads(current.read_text()) if current.exists() else None
        if args.refresh_tailnet:
            if previous and previous.get("boot") and previous.get("tailscale"):
                address = tail_address()
                if address and address != previous.get("tailscale_ip"):
                    install(boot_options(previous), previous)
        elif args.resume:
            if previous and previous.get("boot"):
                install(boot_options(previous), previous)
        elif args.check:
            if not previous:
                raise ValueError("VTM Wolf has not been installed")
            check(previous)
        else:
            args.docker_snap = args.docker_snap or shutil.which("docker") == "/snap/bin/docker"
            install(args, previous)
            if args.autostart:
                enable_boot(args.docker_snap, args.tailscale)
            elif previous and previous.get("boot"):
                subprocess.run(["systemctl", "disable", BOOT_UNIT], check=True)
            if (previous and previous.get("boot") and previous.get("tailscale") and
                    not (args.autostart and args.tailscale)):
                subprocess.run(["systemctl", "disable", "--now", TAIL_TIMER], check=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, ET.ParseError,
            subprocess.SubprocessError, http.client.HTTPException) as exc:
        raise SystemExit(f"VTM Wolf: {exc}") from None
