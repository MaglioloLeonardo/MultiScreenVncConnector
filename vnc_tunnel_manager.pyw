"""Manage Wolf and VNC desktops with verified SSH, local input and portable viewers."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

if sys.platform == "win32":
    import system_windows as system
else:
    import system_linux as system
import presence
import tailnet
import vtm_network
import client_runtime as media
import viewer_controls as controls
import updater
from drawing import icon_parts, make_icon

# ───────────────────────── Connection ─────────────────────────
TVNVIEWER = r"C:\Program Files\TightVNC\tvnviewer.exe"
DISPLAYS = [102, 103, 104, 105]
# Local port of the tunnel to the server's SSH that the user may already have opened in RustDesk.
RUSTDESK_MANUAL_PORT = 2222


def port_for(disp: int) -> int:
    """VNC port of the display, the same on the server and on this PC."""
    return 6000 + (disp - 100)


# No spaces, "@" or leading dash: these go on plink's command line.
USER_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}")


@dataclass
class Server:
    """How to reach the server. It is private, so it is not written in this program, which reads it once
    from a JSON file (see connection.example.json) and then remembers it in the settings."""
    host: str = ""                  # empty: the file has not been read yet
    ssh_port: int = 22
    users: tuple[str, ...] = ()     # the names suggested, the usual one first; others can be added in the window
    password: str = ""              # of SSH. Its first 8 characters are the password of the displays (VNC)
    rustdesk_id: str = ""           # without spaces; empty not to use RustDesk
    rustdesk_password: str = ""     # not the SSH one

    media_host: str = ""           # optional direct LAN/VPN address for video

    tailscale_host: str = ""       # optional Tailscale IPv4, device name or MagicDNS name

    tailscale_enroll: bool = False  # opt in to an application-scoped Tailscale service

    # The two passwords, and whose they are for `system.encrypt`: a user cannot have these names.
    SECRETS = (("password", "the server"), ("rustdesk_password", "RustDesk on the server"))

    def targets(self) -> tuple[tuple[str, int], ...]:
        """Where the SSH service may answer through RustDesk, as seen from the server: tried in order."""
        return ("127.0.0.1", 22), ("127.0.0.1", self.ssh_port), (self.host, self.ssh_port)

    @classmethod
    def checked(cls, data) -> "Server":
        """Raises ValueError, with an explanation for the user, if something is missing or wrong."""
        if not isinstance(data, dict):
            raise ValueError("This is not the file with the server's data.")

        def text(key: str) -> str:
            value = data.get(key, "")
            return str(value) if isinstance(value, (str, int)) and not re.search(r"[\0-\x1f]", str(value)) else ""

        host, port, number = text("host").strip(), text("ssh_port").strip(), "".join(text("rustdesk_id").split())
        users = data.get("users")
        users = tuple(users) if isinstance(users, list) else ()
        wrong = [key for key, right in (
            ("host", HOST_NAME.fullmatch(host)),
            ("tailscale_enroll", isinstance(data.get("tailscale_enroll", False), bool)),
            ("tailscale_host", not data.get("tailscale_host") or tailnet.valid(text("tailscale_host").strip())),
            ("media_host", not data.get("media_host") or HOST_NAME.fullmatch(text("media_host").strip())),
            ("ssh_port", re.fullmatch(r"[0-9]{1,5}", port) and 0 < int(port) < 65536),
            ("users", users and all(isinstance(name, str) and USER_NAME.fullmatch(name) for name in users)),
            ("password", text("password")),
            ("rustdesk_id", not data.get("rustdesk_id") or re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:@-]*", number)),
            ("rustdesk_password", text("rustdesk_password") or not number)) if not right]
        if not host and not text("password"):
            raise ValueError("This is not the file with the server's data.")
        if wrong:
            raise ValueError(f"In the file with the server's data, this is missing or wrong: {', '.join(wrong)}.")
        return cls(host, int(port), users, text("password"), number, text("rustdesk_password"),
                   text("media_host").strip(), text("tailscale_host").strip(), data.get("tailscale_enroll", False))

    @classmethod
    def read(cls, path: str | Path, ask=None) -> "Server":
        """The content of the JSON file. Raises ValueError as `checked` does."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))      # Notepad may add a mark at the start
        except OSError as exc:
            raise ValueError(f"The file cannot be read: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"The file is damaged: there is a mistake in line {exc.lineno}.") from exc
        except ValueError as exc:
            raise ValueError("This is not the file with the server's data.") from exc
        if isinstance(data, dict) and data.get("ask_passwords") is True and ask:
            # Validate the target before asking for any credential. A shared
            # profile may contain only addresses and the intended login.
            preview = cls.checked({**data, "password": "pending", "rustdesk_password": "pending"})
            for field, title in (("password", "SSH"), ("rustdesk_password", "RustDesk")):
                if field == "rustdesk_password" and not preview.rustdesk_id:
                    continue
                value = ask(title, preview)
                if not value:
                    raise ValueError("Connection import cancelled.")
                data[field] = value
        return cls.checked(data)

    def take(self, other: "Server") -> None:
        vars(self).update(vars(other))

    def to_save(self) -> dict:
        """What to write in the settings: like the file, but with the passwords encrypted."""
        data = dict(vars(self), users=list(self.users))
        for key, whose in self.SECRETS:
            data[key] = system.encrypt(whose, data[key]) if data[key] else ""
        return data

    def recall(self, saved: dict) -> bool:
        """Take the data from the settings. False if it is not there, or cannot be read any more."""
        try:
            passwords = {key: system.decrypt(whose, saved[key]) for key, whose in self.SECRETS if saved[key]}
            self.take(self.checked({**saved, **passwords}))
        except (KeyError, TypeError, ValueError, OSError):
            return False
        return True


SERVER = Server()


# ───────────────────────── Settings ─────────────────────────
APP_NAME = "VNC Tunnel Manager"
APP_DIR = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)
TOOLS_DIR = APP_DIR / system.TOOLS          # plink and RustDesk
CONFIG_DIR, DATA_DIR = system.CONFIG_DIR, system.DATA_DIR
RUSTDESK_DIR = system.RUSTDESK_DIR
RUSTDESK_VERSION = "1.5.5"
# The file with the server's data is also looked for next to the program, under this name.
CONNECTION_FILE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().with_name(
    "connection.json")

CONNECT_TIMEOUT = 40                      # seconds to open a tunnel
RETRY_DELAYS = (2, 5, 10, 20, 30)         # waits between one attempt and the next


class Settings:
    """What the user chose, saved at every change. A program cannot write inside its own file, so it
    is kept in another of the user's account: a new version of the program finds it there too."""

    DEFAULTS = {
        "server": {},           # how to reach it, with its passwords encrypted (see `Server`)
        "tailnet": {},          # server identity -> [verified SSH fingerprint, advertised VPN address]
        "host_keys": {},        # "host:port" -> accepted fingerprint
        "plink_path": "",
        "viewer_path": "",
        "profile": "slow",
        "transport": "auto",
        "use_rustdesk": True,   # applies only when the connection has a RustDesk ID
        "screen_modes": {},     # compressed route overrides, keyed by manager display
        "view_only": False,
        "fullscreen": False,
        "controls": controls.DEFAULTS,
        "fit": True,            # shrinks displays larger than the monitor
        "auto_reconnect": False,
        "show_remote_cursor": False,
        "independent_pointers": False,
        "skip_version": "",
        "names": {},            # "102" -> name chosen by the user
        "compression": {},      # "102" -> False where the user turned it off
        "user": "",             # the user name on the server; empty until it is asked
        "users": [],            # names added to the server's
        "passwords": {},        # user name -> its password, if not the usual one (see `system.encrypt`)
        "window": {},           # place of the window, and whether it shows the log
    }

    def __init__(self, path: Path | None = None):
        self.path = path or CONFIG_DIR / "settings.json"
        self.problem = ""           # why the last save failed
        self.data = json.loads(json.dumps(self.DEFAULTS))
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(saved, dict):
            for key, default in self.DEFAULTS.items():
                if isinstance(saved.get(key), type(default)):
                    self.data[key] = saved[key]
            if self.data["transport"] not in media.ROUTES:
                self.data["transport"] = "auto"
            self.data["screen_modes"] = {
                k: v for k, v in self.data["screen_modes"].items()
                if k in {str(d) for d in DISPLAYS} and isinstance(v, str) and v in media.ROUTES
            }

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value
        self.save()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            # On Linux only this account can read it: there may be passwords inside.
            with open(tmp, "w", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
                file.write(json.dumps(self.data, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)
            self.problem = ""
        except OSError as exc:
            self.problem = str(exc)     # the preferences still hold for this session

    def users(self) -> list[str]:
        added = [name for name in self["users"] if isinstance(name, str) and USER_NAME.fullmatch(name)]
        return list(dict.fromkeys((*SERVER.users, *added)))

    def user(self) -> str:
        """The chosen user name. Empty if it has not been asked yet."""
        return self["user"] if self["user"] in self.users() else ""

    def password(self, user: str) -> str:
        """The usual password, unless this user has been given another."""
        try:
            return system.decrypt(user, self["passwords"][user])
        except (KeyError, TypeError, ValueError, OSError):
            return SERVER.password

    def login(self) -> tuple[str, str]:
        user = self.user() or next(iter(self.users()), "")
        return user, self.password(user)


# ───────────────────────── Required programs ─────────────────────────
@dataclass(frozen=True)
class Tool:
    key: str                # settings entry with the path chosen by hand
    exe: str
    title: str
    purpose: str
    folder: str             # subfolder of Program Files
    default: str            # path used by the original program, if there was one
    winget: tuple[str, ...]
    site: str


PLINK = Tool(
    key="plink_path", exe=f"plink{system.EXE}", title="PuTTY (plink)",
    purpose="Opens the encrypted tunnel to the server.",
    folder="PuTTY", default="",
    winget=("--id", "PuTTY.PuTTY", "--scope", "user"),      # without asking for an administrator
    site="https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html")

VIEWER = Tool(
    key="viewer_path", exe="tvnviewer.exe", title="TightVNC Viewer",
    purpose="Shows the server's displays when compression is off.",
    folder="TightVNC", default=TVNVIEWER,
    # Only the viewer: the whole package would also turn on the service that lets others
    # control this PC from the network.
    winget=("--id", "GlavSoft.TightVNC", "--custom",
            "ADDLOCAL=Viewer VIEWER_ADD_FIREWALL_EXCEPTION=0 VIEWER_ASSOCIATE_VNC_EXTENSION=0"),
    site="https://www.tightvnc.com/download/")

RUSTDESK = Tool(                # inside this program: see `rustdesk_program`
    key="", exe=f"rustdesk{system.EXE}", title="RustDesk",
    purpose="Reaches the server when it does not answer directly.",
    folder="RustDesk", default="",
    winget=("--id", "RustDesk.RustDesk"),
    site="https://rustdesk.com/")

# TightVNC Viewer is only for Windows. On Linux our own window shows the displays without compression too.
TIGHTVNC = sys.platform == "win32"
TOOLS = (PLINK, VIEWER, RUSTDESK) if TIGHTVNC else (PLINK, RUSTDESK)


def missing_tools(settings: Settings) -> list[Tool]:
    return [tool for tool in TOOLS if (tool is not RUSTDESK or SERVER.rustdesk_id)
            and tool is not VIEWER and not find_tool(tool, settings)]


def find_tool(tool: Tool, settings: Settings) -> str:
    """Absolute path of the program, or an empty string if it cannot be found."""
    if tool is RUSTDESK:
        return rustdesk_source()
    chosen = settings[tool.key]
    if chosen and os.path.isfile(chosen):
        return chosen
    if tool.default and os.path.isfile(tool.default):
        return tool.default

    candidates = [str(TOOLS_DIR / tool.exe), *system.tool_places(tool)]
    found = [path for path in dict.fromkeys(candidates) if path and os.path.isfile(path)]
    # Among several copies the newest wins: old versions of plink cannot talk to up-to-date
    # servers.
    return max(found, key=system.file_version, default="")


def version_text(path: str) -> str:
    version = system.file_version(path)
    while len(version) > 2 and version[-1] == 0:
        version = version[:-1]
    return ".".join(map(str, version))


# ───────────────────────── Tunnel ─────────────────────────
CLOSED, CONNECTING, OPEN, WAITING, FAILED = "closed", "connecting", "open", "waiting", "failed"


@dataclass(frozen=True)
class Status:
    state: str
    detail: str = ""
    when: float = 0.0           # OPEN: when it opened; WAITING: when the next attempt is due
    code: str = ""              # FAILED: the reason, for the window to decide what to do
    fingerprint: str = ""


@dataclass(frozen=True)
class Failure:
    code: str
    message: str
    retry: bool = False         # is it worth trying again without being asked?


def host_id() -> str:
    return f"{SERVER.host}:{SERVER.ssh_port}"


PUTTY_SESSION = "VncTunnelManager"
KEEPALIVE_SECONDS = 30

PORT_BUSY = Failure("port", "The port on this PC is taken by another program.")

# plink's messages -> explanation. The first that matches counts.
FAILURES = (
    (r"not in manually configured list|WARNING - POTENTIAL SECURITY BREACH|does not match the one",
     Failure("key_changed", "The server shows a fingerprint different from the known one.")),
    (r"host key is not cached|Cannot confirm a host key in batch mode",
     Failure("key_unknown", "You have to confirm the server's fingerprint.")),
    (r"password was not accepted|Access denied|No supported authentication methods|"
     r"Too many authentication failures",
     Failure("auth", "The server refused the user name or the password.")),
    (r"Address already in use", PORT_BUSY),
    (r"Host does not exist|Host not found|getaddrinfo|gethostbyname|in name resolution|"
     r"Name or service not known|associated with hostname|hostname not supported",
     Failure("dns", "The server's address cannot be found. Check your Internet connection.", True)),
    (r"Connection refused",
     Failure("refused", "The server refuses the connection: its SSH service may be off.", True)),
    (r"timed out",
     Failure("timeout", "The server does not answer: it may be off or unreachable.", True)),
    (r"unreachable|Network is down|No route to host|Host is down|Cannot assign requested address",
     Failure("network", "This PC cannot reach the network.", True)),
    (r"connection abort|dropped connection on reset",
     Failure("dropped", "The connection dropped: this PC's network or the server stopped answering.",
             True)),
    (r"unexpectedly closed|reset by peer|Remote side|Disconnected|Broken pipe",
     Failure("dropped", "The server closed the connection.", True)),
    (r"Couldn't agree|no common",
     Failure("crypto", "This version of plink is too old for the server: update PuTTY.")),
)


# ───────────────────────── Route to the server ─────────────────────────
class RouteError(Exception):
    """The server cannot be reached. `failure` says why."""

    def __init__(self, code: str, message: str, retry: bool = False):
        super().__init__(message)
        self.failure = Failure(code, message, retry)


def ssh_answer(host: str, port: int, seconds: float, keep=lambda waited: True) -> str:
    """Try a port: "ssh" if an SSH server answers, otherwise "closed" or "silent".

    `keep` receives the seconds waited so far and stops the attempt by returning false.
    """
    start = time.monotonic()
    try:
        sock = socket.create_connection((host, port), timeout=min(seconds, 5))
    except OSError:
        return "closed"
    with sock:
        sock.settimeout(0.2)
        data = b""
        while (waited := time.monotonic() - start) < seconds and keep(waited):
            try:
                chunk = sock.recv(256)
            except socket.timeout:
                continue
            except OSError:
                return "closed"
            if not chunk:
                return "closed"
            data = (data + chunk)[-512:]
            if b"SSH-" in data:
                return "ssh"
    return "silent"


def read_forwards(text: str) -> tuple[list[tuple[int, str, int]], int, int]:
    """Tunnels saved in RustDesk's file about a computer, and where they are in the text."""
    key = re.search(r"(?m)^port_forwards[ \t]*=[ \t]*\[", text)
    if not key:
        return [], 0, 0
    depth, quote, end = 0, "", len(text)
    for i in range(key.end() - 1, len(text)):
        char = text[i]
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char in "[]":
            depth += 1 if char == "[" else -1
            if depth == 0:
                end = i + 1
                break
    found = re.findall(r"""\[\s*(\d+)\s*,\s*(?:"([^"]*)"|'([^']*)')\s*,\s*(\d+)\s*,?\s*\]""",
                       text[key.start():end])
    return [(int(a), b or c, int(d)) for a, b, c, d in found], key.start(), end


def write_forwards(text: str, forwards: list[tuple[int, str, int]]) -> str:
    """RustDesk's file about a computer with these tunnels in place of its own. The rest stays."""
    _, start, end = read_forwards(text)
    line = "port_forwards = [" + ", ".join(f"[{a}, '{b}', {c}]" for a, b, c in forwards) + "]"
    text = text[:start] + line + ("" if end else "\n") + text[end:]
    # At startup RustDesk deletes the saved computers whose system it does not know.
    platform = "platform = 'Linux'"
    text, empty = re.subn(r"""(?m)^platform[ \t]*=[ \t]*(?:''|"")[ \t]*$""", platform, text)
    if not empty and not re.search(r"(?m)^platform[ \t]*=", text):
        text, table = re.subn(r"(?m)^\[info\][ \t]*$", f"[info]\n{platform}", text, count=1)
        if not table:
            text = text.rstrip("\n") + f"\n\n[info]\n{platform}\n"
    return text


def rustdesk_source() -> str:
    """Where RustDesk would be taken from: this program's copy, unpacked or not, or an installed one."""
    places = (str(TOOLS_DIR / system.RUSTDESK_ARCHIVE.format(RUSTDESK_VERSION)),
              str(DATA_DIR / f"rustdesk-{RUSTDESK_VERSION}" / RUSTDESK.exe), system.RUSTDESK_INSTALLED)
    return next(filter(os.path.isfile, places), "")


def rustdesk_program() -> str:
    """RustDesk ready to run, unpacked the first time. Empty if it is missing."""
    folder = DATA_DIR / f"rustdesk-{RUSTDESK_VERSION}"
    archive = TOOLS_DIR / system.RUSTDESK_ARCHIVE.format(RUSTDESK_VERSION)

    def complete() -> bool:
        """The antivirus may have removed a single file: then everything is unpacked again."""
        return (folder / RUSTDESK.exe).is_file() and (
            not archive.is_file() or system.rustdesk_complete(archive, folder))

    if archive.is_file() and not complete():
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        for old in DATA_DIR.glob("rustdesk-*"):     # other versions, or an unpacking cut short
            shutil.rmtree(old, ignore_errors=True)
        fresh = Path(tempfile.mkdtemp(prefix="rustdesk-", dir=DATA_DIR))
        try:
            system.unpack_rustdesk(archive, fresh)
            for _ in range(20):             # the antivirus may hold files that were just written
                try:
                    os.rename(fresh, folder)
                    break
                except PermissionError:
                    time.sleep(0.25)
        finally:
            shutil.rmtree(fresh, ignore_errors=True)
    if complete():
        return str(folder / RUSTDESK.exe)
    return system.RUSTDESK_INSTALLED if os.path.isfile(system.RUSTDESK_INSTALLED) else ""


class RustDesk:
    """The official RustDesk program, used only for its "TCP tunneling".

    It has no command line version: tunnels are written in its file about the computer to connect
    to, then `--port-forward` opens them. Started this way it does not let anyone control this PC.
    Without arguments it would, so that never happens here.
    """
    MAIN_WINDOW, TUNNEL_WINDOW = system.RUSTDESK_MAIN, system.RUSTDESK_TUNNEL
    LOGIN_PAGE = "3"                    # the address book: until you sign in it is just a Login button
    PORTS = range(46001, 46100)         # our own local ports, easy to recognise in the saved file
    START_TIMEOUT = 40

    def __init__(self, job: "system.ChildJob"):
        self.job = job
        self.proc: subprocess.Popen | None = None
        self.signing: subprocess.Popen | None = None    # on Linux, the copy open to sign in
        self.ports: list[int] = []      # one local port for each of the server's targets
        self.shown = ""                 # the window the user must be able to see, if any
        self.log_mark: dict[tuple[Path, int], int] = {}
        self._put_back()                # in case the program was killed last time

    # ── RustDesk's files ──
    @staticmethod
    def _config(name: str) -> str:
        try:
            return (RUSTDESK_DIR / system.RUSTDESK_CONFIG / name).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return ""

    def peer(self) -> str:
        """The ID to call. If this PC uses a private RustDesk server, ask for the public one."""
        private = re.search(r"""(?m)^custom-rendezvous-server\s*=\s*["'][^"']""",
                            self._config("RustDesk2.toml"))
        return f"{SERVER.rustdesk_id}@public" if private else SERVER.rustdesk_id

    def _peer_file(self) -> Path:
        name = self.peer()
        if re.search(r'[<>:/\\|?*]', name):
            name = "base64_" + base64.b64encode(name.encode()).decode()
        return RUSTDESK_DIR / system.RUSTDESK_CONFIG / "peers" / f"{name}.toml"

    def _save_forwards(self, name: str, change) -> None:
        path = RUSTDESK_DIR / system.RUSTDESK_CONFIG / "peers" / name
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = path.with_suffix(".vtm")
        fresh.write_text(write_forwards(text, change(read_forwards(text)[0])), encoding="utf-8")
        os.replace(fresh, path)

    @staticmethod
    def _aside_file() -> Path:
        return RUSTDESK_DIR / "vnc-tunnel-manager.json"

    def _prepare(self) -> None:
        busy = system.listening_ports(self.PORTS)
        free = (p for p in self.PORTS if p not in busy)
        self.ports = [next(free) for _ in SERVER.targets()]
        ours = [(port, *target) for port, target in zip(self.ports, SERVER.targets())]
        displays = {port_for(d) for d in DISPLAYS}
        name = self._peer_file().name

        def change(saved):
            # A tunnel of the user's on a display port would take it before plink does: it is set
            # aside, on disk so that a crash cannot lose it, and put back at the end.
            aside = [f for f in saved if f[0] in displays]
            if aside:
                self._aside_file().write_text(json.dumps({"file": name, "tunnels": aside}),
                                              encoding="utf-8")
            return [f for f in saved if f[0] not in displays and f[0] not in self.PORTS] + ours

        self._save_forwards(name, change)

    def _put_back(self) -> None:
        """Give RustDesk back the tunnels that `_prepare` set aside."""
        try:
            aside = json.loads(self._aside_file().read_text(encoding="utf-8"))
            tunnels = [(int(a), str(b), int(c)) for a, b, c in aside["tunnels"]]
            self._save_forwards(os.path.basename(aside["file"]),
                                lambda saved: [t for t in tunnels if t not in saved] + saved)
            self._aside_file().unlink()
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _adopt(self) -> bool:
        """The user's own RustDesk may still hold tunnels of ours from last time: it opens a
        computer only once, so asking again would get no answer. True if they are all there."""
        busy, open_now = system.listening_ports(self.PORTS), {}
        for port, *target in read_forwards(self._config(f"peers/{self._peer_file().name}"))[0]:
            if port in self.PORTS and port in busy \
                    and os.path.basename(system.process_path(busy[port])).lower() == RUSTDESK.exe:
                open_now[tuple(target)] = port
        if not all(target in open_now for target in SERVER.targets()):
            return False
        self.ports = [open_now[target] for target in SERVER.targets()]
        return True

    def token(self) -> str:
        """Mark of the RustDesk sign-in, only to see whether it changes: it never leaves here."""
        found = re.search(r"""(?m)^access_token\s*=\s*["']([^"']+)""", self._config("RustDesk_local.toml"))
        return hashlib.sha256(found.group(1).encode()).hexdigest() if found else ""

    def open_on(self, page: str) -> str | None:
        """Choose the page RustDesk's main window opens on. Returns the one there was, None if
        the file was left alone: the sign-in is in there too, so it is never rewritten blindly."""
        path = RUSTDESK_DIR / system.RUSTDESK_CONFIG / "RustDesk_local.toml"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        except (OSError, ValueError):
            return None
        line = re.compile(r"""(?m)^peer-tab-index\s*=\s*["']?(\w*)["']?\s*?(?:\n|\Z)""")
        found = line.search(text)
        text = line.sub("", text)
        if page:
            if not re.search(r"(?m)^\[ui_flutter\]\s*$", text):
                text += "\n[ui_flutter]\n"
            text = re.sub(r"(?m)^\[ui_flutter\][^\n]*\n", f"[ui_flutter]\npeer-tab-index = '{page}'\n", text, count=1)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fresh = path.with_suffix(".vtm")
            fresh.write_text(text, encoding="utf-8")
            os.replace(fresh, path)
        except OSError:
            return None                 # not essential: the menu leads to the sign-in too
        return found.group(1) if found else ""

    @staticmethod
    def _logs() -> dict[tuple[Path, int], bytes]:
        """RustDesk's current logs: ours is in flutter_ffi, the main window writes in the folder itself.

        Every start sets the old file aside and opens a new one with the same name: the number of the
        file tells them apart."""
        logs, folder = {}, RUSTDESK_DIR / system.RUSTDESK_LOGS
        for path in folder.glob("**/*_rCURRENT.log"):
            if path.parent.name in (folder.name, "flutter_ffi"):
                try:
                    with open(path, "rb") as file:
                        logs[path, os.fstat(file.fileno()).st_ino] = file.read()
                except OSError:
                    pass
        return logs

    def mark_log(self) -> None:
        self.log_mark = {key: len(data) for key, data in self._logs().items()}

    def new_log(self) -> str:
        """What RustDesk has written since `mark_log`."""
        new = []
        for key, data in self._logs().items():
            size = self.log_mark.get(key, 0)
            new.append(data[size if size <= len(data) else 0:].decode("utf-8", "replace"))
        return "\n".join(new)

    # ── process ──
    def owner(self) -> int:
        """PID of whoever holds our ports: our RustDesk or the user's."""
        return system.listening_ports(self.ports[:1]).get(self.ports[0], 0) if self.ports else 0

    def running(self) -> bool:
        return bool(self.owner())

    def ours(self) -> bool:
        """Is it the one we started? If the user had one open, that one does the work instead."""
        return bool(self.proc and self.proc.poll() is None)

    def _launch(self, env: dict, *args: str) -> subprocess.Popen:
        try:
            program = rustdesk_program()
        except OSError as exc:
            raise RouteError("rd_start", f"RustDesk could not be prepared: {exc}", True) from exc
        if not program:
            raise RouteError("rd_start", "RustDesk is missing: the antivirus may have removed it.", True)
        try:
            self.errors = tempfile.TemporaryFile()          # a few lines, in case it does not start
            return subprocess.Popen([program, *args], cwd=os.path.dirname(program), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=self.errors, env=env)
        except (OSError, ValueError) as exc:
            raise RouteError("rd_start", f"RustDesk could not be started: {exc}", True) from exc

    def start(self, stopped) -> None:
        self.stop()
        # On Windows a RustDesk that is already open takes over the requests of the others.
        users_own = system.RUSTDESK_HANDS_OVER and system.find_window(self.MAIN_WINDOW, "RustDesk")
        if users_own and self._adopt():
            return
        if users_own and re.search(r"[&#%+]", SERVER.rustdesk_password):
            # A RustDesk that is already open gets the request as an address, which garbles these.
            raise RouteError("rd_start", "Close the RustDesk window and try again.", True)
        try:
            self._prepare()
        except (OSError, ValueError) as exc:
            raise RouteError("rd_start", f"RustDesk could not be started: {exc}", True) from exc
        self.proc = self._launch({**os.environ, **system.RUSTDESK_ENV},
                                 "--port-forward", self.peer(), "--password", SERVER.rustdesk_password)
        self.job.add(self.proc)
        threading.Thread(target=self._tidy_windows, args=(self.proc,), daemon=True).start()
        end = time.monotonic() + self.START_TIMEOUT
        while not self.running():
            if stopped() or time.monotonic() > end or not system.RUSTDESK_HANDS_OVER and not self.ours():
                self.stop()
                self.errors.seek(0)
                library = re.search(rb"(\S+\.so\S*): cannot open", self.errors.read())     # only on Linux
                raise RouteError("rd_start", f"RustDesk does not start: this PC lacks {library[1].decode()}."
                                 if library else "RustDesk does not start. If you already have it open, "
                                                 "close it and try again.", True)
            time.sleep(0.05)

    def open_sign_in(self, stopped) -> None:
        """Show the window where the user signs in."""
        if system.RUSTDESK_SIGN_IN:
            # On Linux the copy with the tunnels cannot show it: this one only does that. It gets the
            # environment of the desktop as it is, because it opens the browser.
            self.signing = self._launch(dict(os.environ), *system.RUSTDESK_SIGN_IN)
            self.job.add(self.signing)
        elif not self.running():
            self.start(stopped)

    def close_sign_in(self) -> None:
        proc, self.signing = self.signing, None
        self._end(proc)

    @staticmethod
    def _end(proc: subprocess.Popen | None) -> None:
        if proc and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                pass

    def _tidy_windows(self, proc: subprocess.Popen) -> None:
        """Keep the tunnel window hidden: RustDesk shows it by itself at startup."""
        end = time.monotonic() + 15
        while time.monotonic() < end and proc.poll() is None:
            for hwnd, kind, title in system.rustdesk_windows(proc.pid):
                hidden = kind == self.TUNNEL_WINDOW or not system.RUSTDESK_HANDS_OVER
                if hidden and kind != self.shown and system.is_visible(hwnd):
                    system.hide_window(hwnd)
                elif system.RUSTDESK_HANDS_OVER and kind == self.MAIN_WINDOW and title == "RustDesk":
                    # With the original title, people opening their own RustDesk would see this
                    # one come up instead.
                    system.set_window_title(hwnd, f"RustDesk ({APP_NAME})")
            time.sleep(0.02)

    def _windows(self, kind: str) -> list[int]:
        pid = self.signing.pid if self.signing else self.owner() or (self.proc.pid if self.proc else 0)
        return [hwnd for hwnd, found, _ in system.rustdesk_windows(pid) if found == kind] if pid else []

    def visible(self, kind: str) -> bool:
        return any(system.is_visible(hwnd) for hwnd in self._windows(kind))

    def show(self, kind: str = TUNNEL_WINDOW) -> bool:
        self.shown = kind
        for hwnd in self._windows(kind):
            system.show_window(hwnd)
            return True
        return False

    def can_hide(self) -> bool:
        return bool(self.shown and self.proc and self.proc.poll() is None)

    def hide(self) -> None:
        self.shown = ""
        if self.proc and self.proc.poll() is None:
            for hwnd, _, _ in system.rustdesk_windows(self.proc.pid):
                if system.is_visible(hwnd):
                    system.hide_window(hwnd)

    def stop(self) -> None:
        """Close our RustDesk, never the user's, and give back the tunnels set aside."""
        self.close_sign_in()
        proc, self.proc = self.proc, None
        self.shown = ""
        self._end(proc)
        self._put_back()


class Route:
    """Prefer a verified Tailscale peer. Keep RustDesk as the optional backup.

    There is one for all the tunnels, which call it from their threads, one at a time.
    """
    SHOW_AFTER = 25             # after this silence RustDesk is waiting for a person
    LOGIN_TIMEOUT = 170         # the server drops whoever has not logged in after 180 s

    def __init__(self, job: "system.ChildJob"):
        self.settings = None
        self._tail_cache = None
        self._tail_until = 0.0
        self.network = vtm_network.Network(job)
        self.rustdesk = RustDesk(job)
        self.use_rustdesk = False
        self.signing_in = False
        self._turn = threading.Lock()
        self._inside: set = set()               # tunnels now passing through RustDesk
        self._best = 0                          # target that answered last time
        self._signed_in = ""                    # token of a sign-in made since the program started

    def address(self, who, stopped, say, log, *, backup=False) -> tuple[str, int]:
        """Host and port for plink. `say` updates the row, `log` writes in the log.

        Whoever gets one must call `leave` when done with it.
        """
        told = False
        while not self._turn.acquire(timeout=0.2):
            if stopped():
                raise RouteError("stopped", "")
            if self.signing_in and not told:
                told = True
                say("Waiting for you to finish signing in to RustDesk")
        try:
            if isinstance(who, Session):
                who.tailscale, who.service_ip = False, ""
            use_service = (not backup and SERVER.tailscale_enroll and isinstance(who, Session)
                           and who._host_key())
            if use_service:
                address = self._service_address(who, stopped, say, log)
            else:
                address = (self._backup if backup else self._find)(stopped, say, log)
            if isinstance(who, Session):
                who.tailscale = bool(who.service_ip) or (not backup and address == self._tail_cache)
            if address in [("127.0.0.1", port) for port in self.rustdesk.ports]:
                self._inside.add(who)
            return address
        finally:
            self._turn.release()

    def _service_address(self, who, stopped, say, log):
        """Under the route lock, restore once or bootstrap over the pinned backup."""
        pin, login = who._host_key(), who._login()
        owner = vtm_network.identity(host_id(), pin, login[0])

        def connect(link):
            if stopped():
                raise RouteError("stopped", "")
            if ssh_answer(link.host, link.port, 5, lambda _: not stopped()) != "ssh":
                raise vtm_network.NetworkError("The VTM network is up but SSH is unreachable. Check the port and grants.")
            who.service_ip = link.target
            log("using built-in Tailscale for SSH and media")
            return link.host, link.port

        try:
            restored = self.network.open(owner, SERVER.ssh_port, stopped, say)
            if restored:
                return connect(restored)
        except vtm_network.NetworkError as exc:
            log(str(exc))
            # A revoked or unavailable service must not silently get another key.
            return self._find(stopped, say, log)
        address = self._find(stopped, say, log)
        if address == self._tail_cache or stopped():
            return address
        try:
            link = self.network.open(owner, SERVER.ssh_port, stopped, say,
                                     lambda: who.register_service(address, login, pin))
            if link:
                result = connect(link)
                if self.rustdesk.ours() and not self._inside:
                    self.rustdesk.stop()
                return result
        except vtm_network.NetworkError as exc:
            log(str(exc) + " Keeping the fallback route.")
        if stopped():
            raise RouteError("stopped", "")
        return address

    def leave(self, who) -> None:
        self._inside.discard(who)

    def close_if_idle(self) -> None:
        if self.rustdesk.proc and self._turn.acquire(blocking=False):
            try:
                self.rustdesk.stop()
            finally:
                self._turn.release()

    def sign_in(self, before: str, stopped) -> bool:
        """Open RustDesk so that the user can sign in. True once it is done, false if they close it.

        It keeps its turn all along, so no tunnel can touch RustDesk in the meantime.
        `before` is the token there was when the question was asked.
        """
        while not self._turn.acquire(timeout=0.2):
            if stopped():
                return False
        rustdesk, window, done, page = self.rustdesk, RustDesk.MAIN_WINDOW, False, None
        self.signing_in = True
        try:
            if not rustdesk.running():
                page = rustdesk.open_on(RustDesk.LOGIN_PAGE)
            rustdesk.open_sign_in(stopped)
            end = time.monotonic() + 10
            while not rustdesk.visible(window) and time.monotonic() < end and not stopped():
                rustdesk.show(window)
                time.sleep(0.2)
            # On Windows closing its window only hides it. A minimised one still counts as visible.
            while not stopped():
                here = rustdesk.visible(window)
                token = rustdesk.token()
                done = token not in ("", before)
                if done or not here:
                    break
                time.sleep(0.5)
            if done:
                self._signed_in = token
                if rustdesk.running() and not rustdesk.ours():
                    raise RouteError("rd_start", "You are signed in. Now close all of RustDesk's windows, the "
                                                 "Port Forward one too, and press Try again.")
            return done
        finally:
            if done or not self._inside:
                if done:
                    time.sleep(1)               # it may still be writing the rest of the account
                rustdesk.stop()                 # it reads the sign-in only when it starts again
            rustdesk.close_sign_in()
            if page is not None and not rustdesk.running():
                rustdesk.open_on(page)
            self.signing_in = False
            self._turn.release()

    def forget(self) -> None:
        """The server is another one: nothing learnt so far holds."""
        self._best = 0
        self._tail_cache, self._tail_until = None, 0.0

    def remembered(self):
        if self.settings:
            fingerprint = self.settings["host_keys"].get(host_id())
            record = self.settings["tailnet"].get(host_id())
            if (fingerprint and isinstance(record, list) and len(record) == 2 and
                    record[0] == fingerprint and tailnet.is_ip(record[1])):
                return record[1]
        return ""

    def peer(self, status):
        # A manual selection is authoritative. Never substitute another device.
        if SERVER.tailscale_host:
            return status.resolve(SERVER.tailscale_host)
        return status.resolve(self.remembered(), SERVER.host, SERVER.media_host)

    def _find(self, stopped, say, log) -> tuple[str, int]:
        if stopped():
            raise RouteError("stopped", "")
        if time.monotonic() >= self._tail_until:
            self._tail_cache = None
            say("Checking Tailscale")
            info = tailnet.status()
            ip = self.peer(info)
            if ip:
                for port in dict.fromkeys((22, SERVER.ssh_port)):
                    if stopped():
                        raise RouteError("stopped", "")
                    if ssh_answer(ip, port, 1.8, lambda _: not stopped()) == "ssh":
                        self._tail_cache = ip, port
                        break
                if not self._tail_cache:
                    log("Tailscale device did not answer on SSH")
            elif info.state == "Running":
                log("No matching Tailscale device. Choose one in Tailscale or let verified SSH learn it.")
            else:
                log("Tailscale unavailable (" + info.state + ")")
            self._tail_until = time.monotonic() + 5
        if stopped():
            raise RouteError("stopped", "")
        if self._tail_cache:
            log("connecting over Tailscale")
            return self._tail_cache
        return self._backup(stopped, say, log)

    def _backup(self, stopped, say, log):
        if not (SERVER.rustdesk_id and self.use_rustdesk):
            if tailnet.is_ip(SERVER.host) or SERVER.host.lower().rstrip(".").endswith(".ts.net"):
                raise RouteError("network", "Tailscale is unavailable. Check your device and SSH access.", True)
            return SERVER.host, SERVER.ssh_port
        rustdesk = self.rustdesk
        reused = rustdesk.running()
        if not reused:
            owner = system.listening_ports([RUSTDESK_MANUAL_PORT]).get(RUSTDESK_MANUAL_PORT)
            if owner and os.path.basename(system.process_path(owner)).lower() == RUSTDESK.exe \
                    and ssh_answer("127.0.0.1", RUSTDESK_MANUAL_PORT, 10, lambda _: not stopped()) == "ssh":
                log(f"using the tunnel already open in RustDesk on port {RUSTDESK_MANUAL_PORT}")
                return "127.0.0.1", RUSTDESK_MANUAL_PORT
        say("Going through RustDesk")
        if reused:
            try:
                return self._through(stopped, say, log)
            except RouteError as exc:
                # If it is still running, other displays are using it or it is the user's own.
                if stopped() or exc.failure.code == "rd_waiting" or rustdesk.running():
                    raise
                log(f"RustDesk has to be restarted: {exc}")
        rustdesk.start(stopped)
        return self._through(stopped, say, log)

    def _through(self, stopped, say, log) -> tuple[str, int]:
        rustdesk = self.rustdesk

        def keep(waited: float) -> bool:
            if waited > self.SHOW_AFTER and not rustdesk.shown \
                    and "handle_peer_info" not in rustdesk.new_log() and rustdesk.show():
                say("Still waiting for RustDesk: if its window asks something, answer there")
                log("RustDesk is taking long: it may be waiting for a password, a code or a confirmation")
            return not stopped() and rustdesk.running()

        targets = SERVER.targets()
        order = sorted(range(len(targets)), key=lambda i: i != self._best)
        inside = False                  # RustDesk on the server let us in
        try:
            for i in order:
                host, port = targets[i]
                rustdesk.mark_log()
                answer = ssh_answer("127.0.0.1", rustdesk.ports[i], self.LOGIN_TIMEOUT, keep)
                if stopped():
                    raise RouteError("stopped", "")
                if answer == "ssh":
                    log(f"RustDesk: the SSH server answers on {host}:{port}")
                    self._best = i
                    rustdesk.hide()
                    return "127.0.0.1", rustdesk.ports[i]
                if answer == "silent" and rustdesk.running():
                    raise RouteError("rd_waiting", "RustDesk was waiting for an answer that never came: "
                                                   "a password, a code or a confirmation on the server. "
                                                   "If its window says the password is wrong, the one stored "
                                                   "in this program has to be changed.")
                text = rustdesk.new_log()
                inside = inside or "handle_peer_info" in text
                self._explain(text, log)
                if not rustdesk.running():
                    # If its window was open, the user closed it: do not bring it up again.
                    raise RouteError("rd_waiting" if rustdesk.shown else "rd_closed", "RustDesk closed "
                                     "before the connection was ready: try again.", not rustdesk.shown)
                log(f"RustDesk: no SSH answer on {host}:{port}")
            if not (rustdesk.ours() or inside):
                raise RouteError("rd_refused", "The RustDesk you have open could not reach the server: its "
                                 "window says why. Close all its windows and try again.", True)
            raise RouteError("rd_refused", "RustDesk reaches the server, but no SSH service answers there: "
                             "it may be off." if inside else
                             "RustDesk cannot reach the SSH service on the server: it may be off, or RustDesk "
                             "there may be refusing this PC. Check its security settings: TCP tunneling, "
                             "allowed addresses, who may connect. After too many attempts it refuses for a "
                             "minute.", True)
        except RouteError as exc:
            ours = rustdesk.ours()
            # After an error RustDesk may listen twice on the same port, so it is closed, unless
            # other displays are working through it.
            if not self._inside:
                rustdesk.stop()
            if exc.failure.code == "rd_login":
                if rustdesk.peer().endswith("@public"):
                    raise RouteError("rd_refused", "RustDesk's public server asks for a sign-in that this PC "
                                     "cannot do, because RustDesk here is set to use a private server.") from exc
                if not ours:
                    raise RouteError("rd_refused", "The RustDesk you have open is not signed in. Sign in there "
                                     "(menu \u2261, Settings, Account), close all its windows, the Port Forward "
                                     "one too, and try again.") from exc
                if self._signed_in and self._signed_in == rustdesk.token():
                    raise RouteError("rd_refused", "You are signed in to RustDesk, but its public server still "
                                     "refuses. It may now want RustDesk on the server signed in with the same "
                                     "account too. Show log has its exact words.") from exc
            raise

    @staticmethod
    def _explain(text: str, log=lambda _: None) -> None:
        """Raise the reason RustDesk wrote, if it concerns the whole connection."""
        # It may be several paragraphs long: it goes on until the next line that starts with a date.
        reasons = re.findall(r"Connection closed: (.*?)(?=^\[\d{4}-|\Z)", text, re.DOTALL | re.MULTILINE)
        if not reasons:
            return
        reason = re.sub(r"\(-?\d+\)$", "", reasons[-1].strip()).strip()
        log("RustDesk says: " + " ".join(reason.split()))
        if re.search(r"\b(log(ged|ging)?|sign(ed|ing)?)[ -]?in\b", reason, re.IGNORECASE):
            raise RouteError("rd_login", "RustDesk asks you to sign in with a free account, just once.")
        if re.search(r"ID does not exist", reason, re.IGNORECASE):
            raise RouteError("rd_offline", f"RustDesk does not know the ID {SERVER.rustdesk_id}: compare it with the "
                             "one RustDesk shows on the server.", True)
        if re.search(r"offline|not exist", reason, re.IGNORECASE):
            raise RouteError("rd_offline", f"The server is not online in RustDesk (ID {SERVER.rustdesk_id}): "
                             "it may be off, or RustDesk may not be running there.", True)
        parts = [part.strip() for part in reason.splitlines() if part.strip()] or ["no reason given"]
        # The public server opens every refusal with the same sentence: the reason is the next one.
        general = len(parts) > 1 and re.match(r"the connection is not allowed", parts[0], re.IGNORECASE)
        hint = (" Check your Internet connection."
                if re.search(r"os error|failed to lookup address|^Failed to connect to ", reason) else "")
        raise RouteError("rd_network", f"RustDesk cannot connect: {parts[bool(general)].rstrip('. ')}.{hint}", True)


# ───────────────────────── SSH connection ─────────────────────────
def write_password_file(plink: str, password: str) -> str:
    """With -pwfile the password does not show up in the list of processes.

    PuTTY versions before 0.77 only know -pw: for those the answer is empty.
    """
    if system.file_version(plink) < (0, 77):
        return ""
    handle, path = tempfile.mkstemp(prefix="vtm-")
    with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
        stream.write(password)
    return path


def forget_password_file(path: str) -> None:
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def ssh_command(plink: str, host: str, port: int, host_key: str, login: tuple[str, str],
                password_file: str, *options) -> list[str]:
    """plink's command line up to the server. A command to run there may follow."""
    user, password = login
    cmd = [plink]
    if system.prepare_putty_session(PUTTY_SESSION, KEEPALIVE_SECONDS):
        cmd += ["-load", PUTTY_SESSION]
    cmd += ["-ssh", "-P", str(port), "-batch", *options]
    cmd += ["-pwfile", password_file] if password_file else ["-pw", password]
    if host_key:
        cmd += ["-hostkey", host_key]
    return cmd + [f"{user}@{host}"]


class PlinkOutput:
    """Understands what is going on by reading the lines plink writes with -v."""

    def __init__(self, port: int):
        self.port = port
        self.ready = False
        self.fingerprint = ""
        self.last_error = ""
        self.failure: Failure | None = None

    def feed(self, line: str) -> str:
        """Take a line. Returns "ready", "refused", "served", "port" or ""."""
        key = re.search(r"\b(?:ssh|ecdsa|rsa|sk)-\S+\s+\d+\s+(SHA256:[A-Za-z0-9+/=]+)", line)
        if key:
            self.fingerprint = key.group(1)
        if re.search(r"Forwarded connection refused by remote", line):
            return "refused"
        if "Forwarded port opened successfully" in line:
            return "served"
        if re.search(rf"Local port .*\b{self.port} forwarding to ", line):
            if "failed" in line:
                self.failure = PORT_BUSY
                return "port"
            self.ready = True
            self.failure = None         # a first login method that was refused no longer matters
            return "ready"
        for pattern, failure in FAILURES:
            if re.search(pattern, line, re.IGNORECASE):
                # The first causes listed explain more than the consequences that follow.
                if self.failure is None or self._rank(failure) < self._rank(self.failure):
                    self.failure = failure
                break
        if line.startswith("FATAL ERROR:"):
            self.last_error = line[len("FATAL ERROR:"):].strip()
        elif self.last_error == "Unable to open connection:" or line == "Unable to open connection:":
            self.last_error = line      # the reason is on the next line
        return ""

    @staticmethod
    def _rank(failure: Failure) -> int:
        return next(i for i, (_, f) in enumerate(FAILURES) if f is failure)

    def verdict(self) -> Failure:
        if self.failure:
            return self.failure
        if self.ready:
            return Failure("dropped", "The connection dropped.", True)
        return Failure("unknown", f"plink stopped: {self.last_error or 'no explanation'}.")


class Session:
    """A tunnel from the click that opens it until it is closed, reconnections included.

    It works in a thread of its own. It talks to the window only through `post`.
    """

    def __init__(self, disp, plink, host_key, auto_reconnect, post, job, previous=None, route=None,
                 login=lambda: (SERVER.users[0], SERVER.password)):
        self.disp, self.port, self.plink = disp, port_for(disp), plink
        self.tailscale, self.service_ip = False, ""
        self.endpoint = SERVER.host, SERVER.ssh_port       # where plink connects: it depends on the route
        self._host_key, self._auto_reconnect, self._login = host_key, auto_reconnect, login
        self._post_raw, self._job, self._previous, self._route = post, job, previous, route
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._run, name=f"tunnel-{disp}", daemon=True)

    # ── called by the window ──
    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kill()

    def stopped(self) -> bool:
        return self._stop.is_set()

    def alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout)

    # ── thread of the tunnel ──
    def _status(self, state: str, **fields) -> None:
        self._post_raw(self, "status", Status(state, **fields))

    def _log(self, text: str) -> None:
        self._post_raw(self, "log", text)

    def _kill(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.kill()

    def _run(self) -> None:
        if self._previous:              # the port is free only once the old plink has ended
            self._previous.join(5)
            self._previous = None
        opened_before, attempt = False, 0
        while not self._stop.is_set():
            self._status(CONNECTING)
            try:
                failure, output, opened_for = self._attempt()
            except OSError as exc:
                failure, output, opened_for = Failure("start", f"plink could not be started: {exc}"), None, 0
            if self._stop.is_set():
                break
            self._log(failure.message)
            if opened_for:
                opened_before = True
                if opened_for > 60:     # it was a good connection: start again from the short waits
                    attempt = 0
            # If it worked before, even a network error never seen deserves another attempt.
            retry = failure.retry or failure.code == "unknown"
            # A drop before the tunnel even opens can happen, mostly inside RustDesk: try once more.
            once = failure.code == "dropped" and attempt == 0
            if not (retry and (opened_before or once) and self._auto_reconnect()):
                self._status(FAILED, detail=failure.message, code=failure.code,
                             fingerprint=output.fingerprint if output else "")
                return
            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            attempt += 1
            self._status(WAITING, detail=failure.message, when=time.monotonic() + delay)
            self._stop.wait(delay)

    def _attempt(self) -> tuple[Failure, PlinkOutput, float]:
        """One connection: the port, the route, then plink from start to end."""
        output = PlinkOutput(self.port)
        owner = system.listening_ports([self.port]).get(self.port)
        if owner is not None:
            program = os.path.basename(system.process_path(owner)) or "another program"
            return Failure("port", f"Port {self.port} is already taken by {program}."), output, 0
        if not self._route:
            return self._connect(output)
        try:
            self.endpoint = self._route.address(
                self, self.stopped, lambda text: self._status(CONNECTING, detail=text), self._log)
            failure, output, duration = self._connect(output)
            # A peer can drop after the banner probe. Never retry a rejected
            # identity, host key or password on a different path.
            if self.tailscale and failure.code in ("timeout", "refused", "dropped", "network", "dns"):
                self._route._tail_until = 0.0
                if not duration and not self.stopped() and SERVER.rustdesk_id and self._route.use_rustdesk:
                    self._log("Tailscale connection failed before login. Trying the RustDesk backup.")
                    self.endpoint = self._route.address(
                        self, self.stopped, lambda text: self._status(CONNECTING, detail=text),
                        self._log, backup=True)
                    return self._connect(PlinkOutput(self.port))
            return failure, output, duration
        except RouteError as exc:
            return exc.failure, getattr(exc, "output", output), 0
        finally:
            self._route.leave(self)

    def register_service(self, address, login, pin):
        """Use a separate non-interactive SSH channel. Never log the reply."""
        if not pin or pin != self._host_key() or login != self._login() or self.stopped():
            raise RouteError("stopped", "")
        path = write_password_file(self.plink, login[1])
        if not path:
            raise vtm_network.NetworkError("Registration requires Plink 0.77 or later.")
        try:
            cmd = ssh_command(self.plink, *address, pin, login, path, "-T", "-v")
            with subprocess.Popen([*cmd, vtm_network.COMMAND], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, **system.POPEN) as proc:
                self._job.add(proc)
                deadline = time.monotonic() + 27
                while not self.stopped() and time.monotonic() < deadline:
                    try:
                        reply, errors = proc.communicate(timeout=.2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                else:
                    proc.kill()
                    proc.communicate()
                    if self.stopped():
                        raise RouteError("stopped", "")
                    raise vtm_network.NetworkError("Registration over SSH timed out.")
                if proc.returncode:
                    output = PlinkOutput(0)
                    for line in errors.decode("utf-8", "replace").splitlines():
                        output.feed(line)
                    failure = output.verdict()
                    if failure.code in ("key_changed", "key_unknown", "auth", "crypto"):
                        error = RouteError(failure.code, failure.message)
                        error.output = output
                        raise error
                    raise vtm_network.NetworkError("Registration unavailable. Check server/setup-enrollment.sh.")
                return vtm_network.parse_reply(reply)
        finally:
            forget_password_file(path)

    def _connect(self, output: PlinkOutput) -> tuple[Failure, PlinkOutput, float]:
        login = self._login()
        password_file = write_password_file(self.plink, login[1])
        opened_at, timed_out = 0.0, threading.Event()

        def give_up():
            timed_out.set()
            self._kill()

        watchdog = threading.Timer(CONNECT_TIMEOUT, give_up)
        watchdog.daemon = True
        try:
            with self._lock:
                if self._stop.is_set():
                    return Failure("stopped", ""), output, 0
                self._proc = subprocess.Popen(
                    ssh_command(self.plink, *self.endpoint, self._host_key(), login, password_file,
                                "-N", "-v", "-L", f"{self.port}:localhost:{self.port}"),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    **system.POPEN)
            proc = self._proc
            self._job.add(proc)
            watchdog.start()
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                forget_password_file(password_file)     # plink reads it before writing anything
                self._log(line)
                event = output.feed(line)
                if event == "ready":
                    watchdog.cancel()
                    opened_at = time.monotonic()
                    self._status(OPEN, when=opened_at)
                elif event == "port":
                    self._kill()        # plink would stay connected without the tunnel
                elif event == "refused" and opened_at:
                    self._status(OPEN, when=opened_at,
                                 detail=f"The tunnel is there, but display :{self.disp} does not "
                                        "answer on the server: it may be off.")
                elif event == "served" and opened_at:
                    self._status(OPEN, when=opened_at)
            proc.wait()
            proc.stderr.close()
        finally:
            watchdog.cancel()
            forget_password_file(password_file)
        if timed_out.is_set() and not opened_at:
            return Failure("timeout", "The server does not answer: it may be off or unreachable.",
                           True), output, 0
        return output.verdict(), output, (time.monotonic() - opened_at) if opened_at else 0


# ───────────────────────── Screens ─────────────────────────
@dataclass(frozen=True)
class Profile:
    title: str
    encoding: str               # for TightVNC Viewer
    levels: tuple[int, int]     # without compression: zlib and JPEG, from 0 to 9
    mbit: int                   # with compression: most bandwidth used, in Mbit/s
    quality: int                # with compression: 18 = nearly perfect, 30 = lighter


# "slow" has the values of the original programs, for both ways of seeing a display.
PROFILES = {
    "slow": Profile("Slow line", "zrle", (9, 3), 8, 23),
    "normal": Profile("Normal line", "tight", (6, 6), 15, 21),
    "fast": Profile("Fast line", "tight", (1, 9), 30, 19),
}


@dataclass
class Screen:
    """An open window on a display."""
    compressed: bool            # H.265 or ordinary VNC
    proc: subprocess.Popen
    started: float
    place: tuple | None = None  # where the window has to go, until it gets there
    placed: float = 0.0         # when it was first put there
    internal: bool = True
    media_id: str = ""
    last_media: str = ""


def builtin_viewer(settings: Settings, compressed: bool) -> bool:
    # The internal RFB client can ask the server to paint the shared pointer in its images.
    if compressed or not TIGHTVNC or settings["show_remote_cursor"] or settings["independent_pointers"]:
        return True
    raw = settings.get("controls", {"enabled": False}) if isinstance(settings, dict) else settings["controls"]
    options = controls.preferences(raw)
    return options["enabled"] or options["shortcut"] != controls.DEFAULT_KEY


def viewer_command(viewer: str, disp: int, profile: Profile, view_only: bool,
                   fullscreen: bool, fit: bool = False) -> list[str]:
    # VNC only looks at the first 8 characters of the password. By passing just those, the whole
    # password, which is also the SSH one, does not show up in the process list.
    zlib, jpeg = profile.levels
    cmd = [viewer, "-host=localhost", f"-port={port_for(disp)}", f"-password={SERVER.password[:8]}",
           f"-encoding={profile.encoding}", f"-compressionlevel={zlib}", f"-jpegimagequality={jpeg}",
           "-copyrect=yes", "-mousecursor=local", f"-scale={'auto' if fit else 100}",
           "-useclipboard=yes"]
    if system.file_version(viewer) >= (4,):
        # TightVNC 4 warns that VNC is not encrypted. Here the traffic is already inside the SSH
        # tunnel. Version 2.8 does not know this option and would stop.
        cmd.append("-unencrypted=allow")
    if view_only:
        cmd.append("-viewonly=yes")
    if fullscreen:
        cmd.append("-fullscreen=yes")
    return cmd


WITHOUT_COMPRESSION = 3         # exit code of `run_video`


def video_libraries_missing() -> bool:
    return any(importlib.util.find_spec(name) is None for name in ("av", "pygame"))


def video_command(options: dict) -> list[str]:
    """Another copy of this program that only shows a display: see `run_video`."""
    program = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    return [*program, "--video", json.dumps(options)]


class RemoteCommand:
    """A command running on the server through plink, for video or independent input."""

    # plink's own lines once the command has started: they say nothing about the command.
    CHATTER = re.compile(r"(Session|Server|Remote side) sent |Sent EOF|Main session channel closed|"
                         r"All channels closed|Disconnected|FATAL ERROR|Remote side unexpectedly|"
                         r"(Initiating|Received) (key|new)|Re-?key|(Network error: )?(Connection (reset|timed out)|"
                         r"Broken pipe|No route to host|Network is unreachable)", re.IGNORECASE)

    def __init__(self, options: dict, script: str, user: str, *, duplex=False):
        if duplex and not options["host_key"]:
            raise OSError("Unverified SSH host")
        self._close_lock = threading.Lock()
        self._output = PlinkOutput(0)
        login = user, Settings(Path(options["settings"])).password(user)
        self._password_file = write_password_file(options["plink"], login[1])
        if duplex and not self._password_file:
            raise OSError("This mode requires plink 0.77 or later")
        self._job = system.ChildJob()              # however this process ends, plink ends too
        try:
            self._proc = subprocess.Popen(
                [*ssh_command(options["plink"], options["host"], options["port"], options["host_key"],
                              login, self._password_file, "-v", "-T"), script],
                stdin=subprocess.PIPE if duplex else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                **system.POPEN)
        except OSError:
            forget_password_file(self._password_file)
            self._job.close()
            raise
        self._job.add(self._proc)
        self.stdin = self._proc.stdin
        self.stdout = self._proc.stdout

    def messages(self):
        """The lines the command writes on stderr, without plink's."""
        started = False
        while True:
            try:
                raw = self._proc.stderr.readline()
            except (OSError, ValueError):
                return  # the viewer closed the stream
            if not raw:
                return
            forget_password_file(self._password_file)       # plink reads it before writing anything
            line = raw.decode("utf-8", "replace").strip()
            if not started:
                self._output.feed(line)
                started = line.startswith("Started a shell/command")
            elif line and self.CHATTER.match(line):
                if line.startswith("FATAL ERROR"):
                    self._output.feed(line)
            elif line:
                yield line

    def explain(self) -> str:
        """Why SSH failed. Empty if it was not SSH's fault."""
        return self._output.failure.message if self._output.failure else ""

    def close(self) -> None:
        with self._close_lock:
            if self._proc.poll() is None:
                self._proc.kill()
                self._proc.wait()
            self._job.close()
            for pipe in (self.stdin, self.stdout, self._proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass  # the other side may already have hung up
            forget_password_file(self._password_file)


def run_video(options: dict) -> int:
    """The process of our own screen window. It lives apart because pygame wants a main thread of its own.

    Returns WITHOUT_COMPRESSION if it failed and the user wants to see the display anyway."""
    system.prepare_process(video=True)
    from video_window import VideoError, VideoOptions, VideoWindow

    if not SERVER.recall(Settings(Path(options["settings"]))["server"]) and not SERVER.host:
        system.show_error(APP_NAME, "The server's data cannot be read any more: choose its file again.")
        return 1
    disp, profile = options["disp"], PROFILES.get(options["profile"], PROFILES["slow"])
    compressed = options["compressed"]
    media.report(options, "prepare")
    try:
        media.prepare()
    except OSError as exc:
        system.show_error(APP_NAME, str(exc))
        return 1
    failures = []
    transport = options.get("transport", "auto")
    rustdesk = options.get("rustdesk", False)
    service_ip = options.get("service_ip", "")
    if not tailnet.is_ip(service_ip) or not re.fullmatch(r"127(?:\.[0-9]{1,3}){3}", options.get("host", "")):
        service_ip = ""
    via_tail = (not rustdesk and options.get("tailscale") is True
                and (bool(service_ip) or tailnet.is_ip(options.get("host"))))
    routes = deque(media.routes(transport, compressed, rustdesk))
    udp_failed = False
    while routes:
        backend = routes.popleft()
        media.report(options, "try-" + backend)
        try:
            if backend == "udp":
                media.prepare(udp=True)
            spec = VideoOptions(
                disp, options["vnc_port"], SERVER.password[:8], options["name"], profile.mbit,
                profile.quality, options["fullscreen"], options["view_only"],
                options["user"], tuple(options["users"]), None if compressed else profile.levels,
                compressed or options["fit"], show_remote_cursor=options.get("show_remote_cursor", False),
                independent_pointers=options.get("independent_pointers", False), icon=icon_parts(COLORS),
                settings=options["settings"], media_host=options["host"] if via_tail else SERVER.media_host or SERVER.host,
                backend=backend, rustdesk=rustdesk, tailscale=via_tail, service_ip=service_ip if via_tail else "")

            def connected():
                label = "udp-fallback" if backend == "legacy" and udp_failed else backend
                if backend == "wolf" and getattr(window.stream, "relayed", False) is True:
                    label = "wolf-rd" if rustdesk else "wolf-ssh"
                elif via_tail and backend in ("wolf", "udp"):
                    label = backend + "-ts"
                media.report(options, label)
            window = VideoWindow(spec, options["vnc_port"],
                                 lambda script, user: RemoteCommand(options, script, user),
                                 lambda script, user: RemoteCommand(options, script, user, duplex=True),
                                 connected=connected)
            window.run()
            return 0
        except (VideoError, OSError) as exc:
            udp_failed |= backend == "udp"
            label = media.route_label(backend, rustdesk, tailscale=via_tail)
            failures.append(f"{label} - {exc}")
            if backend == "wolf" and transport == "wolf":
                # Keep Wolf only strict unless the operator chooses a one-off
                # fallback. Never change the saved profile on a failed launch.
                if not system.ask(f"Display :{disp}", failures[-1] +
                                  "\n\nUse VNC with H.265 over SSH for this session?"):
                    return 1
                routes.append("legacy")
    error = "\n\n".join(failures)
    if not compressed:
        system.show_error(f"Display :{disp}", error)
    elif system.ask(f"Display :{disp}", error + "\n\nOpen the display without compression?"):
        return WITHOUT_COMPRESSION
    return 1


# ───────────────────────── Window ─────────────────────────
COLORS = {
    "bg": "#10141c", "card": "#191f2a", "line": "#30394a", "field": "#0d1118",
    "text": "#f1f5fb", "muted": "#a7b5ca", "on_accent": "#071828",
    "accent": "#81caff", "accent_hover": "#a3daff", "accent_off": "#244464",
    "hover": "#313f54", "button": "#242e3e", "outline": "#414f65",
    "idle": "#8292a9", "ok": "#67e0b2", "busy": "#ffcb7a", "error": "#ff9d98",
}


VIDEO_MODES = {
    # Short row label, menu description, caption when the screen is closed.
    "auto": ("Auto", "Auto   ·   Wolf first, then VNC", "Wolf → VNC"),
    "wolf": ("Wolf only", "Wolf only   ·   H.265 video", "H.265"),
    "udp": ("VNC · UDP", "VNC   ·   Direct UDP, then SSH", "UDP → SSH"),
    "legacy": ("VNC · SSH", "VNC   ·   H.265 over SSH", "H.265 · TCP"),
    "raw": ("Classic VNC", "Classic VNC   ·   No H.265", "RFB · SSH"),
}


def video_menu(parent, changed):
    button = ttk.Menubutton(parent, style="Video.TMenubutton", width=12)
    menu = tk.Menu(button, tearoff=False, background=COLORS["button"], foreground=COLORS["text"],
                   activebackground=COLORS["accent_off"], activeforeground=COLORS["text"],
                   selectcolor=COLORS["accent"], font=system.font(10))
    button.configure(menu=menu)
    selected = tk.StringVar(parent)
    for key, (_, label, _) in VIDEO_MODES.items():
        menu.add_radiobutton(label=label, variable=selected, value=key, command=lambda k=key: changed(k))
    return button, menu, selected


def _rounded(left, top, right, bottom, radius):
    """Signed distance to a rounded rectangle, for antialiased Tk images."""
    def distance(x, y):
        dx = max(left - x, x - right) + radius
        dy = max(top - y, y - bottom) + radius
        return (max(dx, 0) ** 2 + max(dy, 0) ** 2) ** 0.5 + min(max(dx, dy), 0) - radius
    return distance


def _display_icon(root, size, state=None):
    """The monitor in the title and the smaller status monitors in the table."""
    from drawing import paint, segment

    c, unit = COLORS, size / 36
    bg = c["card" if state else "bg"]
    outline = c["muted" if state else "accent"]
    light = c[state or "ok"]

    def box(*args):
        return _rounded(*(x * unit for x in args))

    def dot(r):
        return segment(27 * unit, 24 * unit, 27 * unit, 24 * unit, r * unit)

    return paint(root, size, size, bg,
                 (outline, box(15, 23, 19, 30, 1)), (outline, box(9, 29, 25, 31, 1)),
                 (outline, box(1, 5, 33, 26, 4)), (bg, box(3, 7, 31, 24, 2)),
                 (light, box(7, 11, 16, 13, 1)), (light, box(7, 15, 23, 17, 1)),
                 (bg, dot(6.6)), (light, dot(4.5)))


def _button_styles(root, style, px):
    """Nine-slice images keep the corner radius constant at every button width."""
    from drawing import paint

    c, corner = COLORS, px(6)
    size = 2 * corner + 3
    root.surfaces = {}

    def surface(bg, edge, fill):
        key = bg, edge, fill
        if key not in root.surfaces:
            small = paint(root, size, size, c[bg],
                          (c[edge], _rounded(0, 0, size, size, corner)),
                          (c[fill], _rounded(1, 1, size-1, size-1, corner-1)))
            # Tk tiles the centre and edges. A one-pixel tile would require
            # thousands of draws per button for every frame of a resize.
            border = corner + 1
            width, height = px(96), px(24)
            image = tk.PhotoImage(master=root, width=2*border+width, height=2*border+height)

            def spans(length):
                return ((0, border, 0, 1), (border, border+1, border, length),
                        (border+1, size, border+length, 1))

            for x1, x2, x, zx in spans(width):
                for y1, y2, y, zy in spans(height):
                    root.tk.call(str(image), "copy", str(small), "-from", x1, y1, x2, y2,
                                 "-to", x, y, "-zoom", zx, zy)
            root.surfaces[key] = image
        return root.surfaces[key]

    for kind, bg in (("Action", "bg"), ("Tunnel", "card"), ("Open", "card"), ("Choice", "bg")):
        primary, choice = kind == "Open", kind == "Choice"
        fill = "accent" if primary else "card" if choice else "button"
        hover = "accent_hover" if primary else "hover"
        edge = "accent" if primary else "outline" if kind == "Tunnel" else "line"
        element = kind + ".surface"
        name = kind + (".Toolbutton" if choice else ".TButton")
        style.element_create(element, "image", surface(bg, edge, fill),
                             ("disabled", surface(bg, "line", bg)),
                             ("selected", "focus", surface(bg, "text", "accent_off")),
                             ("selected", surface(bg, "accent", "accent_off")),
                             ("focus", surface(bg, "text" if primary else "accent", fill)),
                             ("active", surface(bg, edge, hover)),
                             border=corner+1, width=size, height=size, padding=0, sticky="nswe")
        style.layout(name, [(element, {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})])
        style.configure(name, padding=(px(9), px(6)), anchor="center", font=system.font(10, primary),
                        foreground=c["on_accent" if primary else "text"])
        style.map(name, foreground=[("disabled", c["idle"]), ("selected", c["accent"])])


def apply_style(root: tk.Misc) -> None:
    c, font = COLORS, system.font
    system.prepare_look(root, c)
    scale = root.winfo_fpixels("1i") / 96

    def px(value):
        return max(1, round(scale * value))

    style = ttk.Style(root)
    style.theme_use("clam")
    root.configure(bg=c["bg"])
    style.configure(".", background=c["bg"], foreground=c["text"], font=font(10),
                    bordercolor=c["line"], lightcolor=c["line"], darkcolor=c["line"],
                    focuscolor=c["accent"])
    style.configure("Card.TFrame", background=c["card"])
    style.configure("Border.TFrame", background=c["line"])
    for name, extra in {
        "Title.TLabel": {"font": font(16, bold=True)},
        "Section.TLabel": {"font": font(12, bold=True)},
        "Version.TLabel": {"foreground": c["accent"], "font": font(9, bold=True),
                           "background": c["accent_off"], "padding": (px(6), px(2))},
        "Muted.TLabel": {"foreground": c["muted"], "font": font(9)},
        "Card.TLabel": {"background": c["card"]},
        "Name.TLabel": {"background": c["card"], "font": font(11, bold=True)},
        "Status.TLabel": {"background": c["card"], "foreground": c["muted"]},
        "Column.TLabel": {"background": c["card"], "foreground": c["muted"], "font": font(9)},
        "Heading.TLabel": {"background": c["card"], "foreground": c["muted"], "font": font(9, bold=True)},
        "Route.TLabel": {"background": c["card"], "foreground": c["accent"], "font": font(9, bold=True)},
        "Error.TLabel": {"background": c["card"], "foreground": c["error"]},
    }.items():
        style.configure(name, **extra)

    style.configure("TButton", background=c["button"], foreground=c["text"], padding=(10, 5),
                    lightcolor=c["button"], darkcolor=c["button"], borderwidth=1,
                    relief="solid", anchor="center")
    style.map("TButton",
              background=[("disabled", c["bg"]), ("active", c["hover"])],
              foreground=[("disabled", c["idle"])],
              bordercolor=[("focus", c["accent"])])
    style.configure("Primary.TButton", background=c["accent"], foreground=c["on_accent"],
                    bordercolor=c["accent"], lightcolor=c["accent"], darkcolor=c["accent"])
    style.map("Primary.TButton",
              background=[("disabled", c["accent_off"]), ("active", c["accent_hover"])],
              foreground=[("disabled", c["muted"])],
              bordercolor=[("focus", c["text"])])
    _button_styles(root, style, px)
    style.configure("More.Tunnel.TButton", padding=(px(3), px(6)), width=3)
    style.configure("TEntry", fieldbackground=c["field"], foreground=c["text"],
                    insertcolor=c["text"], selectbackground=c["accent"], selectforeground=c["on_accent"],
                    lightcolor=c["field"], darkcolor=c["field"], padding=(6, 4))
    style.map("TEntry", bordercolor=[("focus", c["accent"])],
              fieldbackground=[("disabled", c["card"]), ("readonly", c["card"])])
    style.configure("Horizontal.TProgressbar", troughcolor=c["field"], background=c["accent"],
                    bordercolor=c["field"], darkcolor=c["accent"], lightcolor=c["accent"],
                    borderwidth=0, thickness=6)
    style.configure("Vertical.TScrollbar", background=c["line"], troughcolor=c["field"],
                    bordercolor=c["field"], arrowcolor=c["muted"])
    style.map("Vertical.TScrollbar", background=[("active", c["hover"]), ("pressed", c["muted"])])
    style.configure("TSeparator", background=c["line"])
    system.draw_marks(root, style, c)

    style.configure("TMenubutton", background=c["card"], padding=(8, 2), borderwidth=1, relief="solid",
                    arrowcolor=c["muted"], font=font(10, bold=True))
    style.configure("Video.TMenubutton", background=c["button"], bordercolor=c["outline"],
                    lightcolor=c["button"], darkcolor=c["button"], arrowcolor=c["accent"],
                    padding=(px(7), px(3)), font=font(10))
    style.map("TMenubutton", background=[("active", c["hover"])], bordercolor=[("focus", c["accent"])])


def window_state(window: tk.Tk) -> str:
    """"normal", "zoomed" (maximized) or something else. X11 does not count "zoomed" as a state."""
    if window.state() == "normal" and window.tk.call("tk", "windowingsystem") == "x11" \
            and window.attributes("-zoomed"):
        return "zoomed"
    return window.state()


def maximize(window: tk.Tk) -> None:
    if window.tk.call("tk", "windowingsystem") == "x11":
        window.attributes("-zoomed", True)
    else:
        window.state("zoomed")


def make_modal(window: tk.Toplevel) -> None:
    """Keep the other windows from answering. X11 refuses until the window is on the screen."""
    try:
        window.grab_set()
    except tk.TclError:
        if window.winfo_exists():
            window.after(50, make_modal, window)


def duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "for less than a minute"
    if minutes < 60:
        return f"for {minutes} min"
    return f"for {minutes // 60} h {minutes % 60:02d} min"


def _paint(widget, **options):
    """Skip redundant Tcl calls and redraws on recurring status updates."""
    if options != getattr(widget, "_last_paint", None):
        widget.configure(**options)
        widget._last_paint = options


class Row:
    """A row of the window: a display with its status and its buttons."""

    def __init__(self, app: "TunnelManagerApp", parent: ttk.Frame, index: int, disp: int):
        self.app, self.disp = app, disp
        px = app.px
        pad = {"pady": px(4 if app.compact else 7)}
        ttk.Frame(parent, style="Border.TFrame", height=1).grid(    # row 0 has the titles of the columns
            row=index * 2 + 1, column=0, columnspan=7, sticky="ew")
        line = index * 2 + 2

        self.dot = ttk.Label(parent, style="Card.TLabel")
        self.dot.grid(row=line, column=0, padx=(px(12), px(10)), **pad)
        identity = ttk.Frame(parent, style="Card.TFrame")
        identity.grid(row=line, column=1, sticky="ew", padx=(0, px(8)), **pad)
        self.name = ttk.Label(identity, style="Name.TLabel", width=1, wraplength=px(112))
        self.port = ttk.Label(identity, style="Column.TLabel", width=1, wraplength=px(112))

        status = ttk.Frame(parent, style="Card.TFrame")
        status.grid(row=line, column=2, sticky="ew", **pad)
        self.text = ttk.Label(status, style="Status.TLabel", width=1, wraplength=px(220))
        self.viewers = ttk.Label(status, style="Column.TLabel", width=1, wraplength=px(220))
        for label in (self.name, self.port, self.text, self.viewers):
            label.pack(fill="x")

        video = ttk.Frame(parent, style="Card.TFrame")
        video.grid(row=line, column=3, padx=px(8), **pad)
        self.video_button, self.video_menu, self.mode = video_menu(video, lambda mode: app.set_mode(mode, disp))
        self.video_button.grid(row=0, column=0, sticky="ew")
        self.route = ttk.Label(video, style="Route.TLabel")
        self.route.grid(row=1, column=0, pady=(px(2), 0))
        self.tunnel = ttk.Button(parent, style="Tunnel.TButton", width=12,
                                 command=lambda: app.toggle_tunnel(disp))
        self.tunnel.grid(row=line, column=4, padx=(px(6), px(8)), **pad)
        self.screen = ttk.Button(parent, text="Open screen", style="Open.TButton", width=12,
                                 command=lambda: app.open_screen(disp))
        self.screen.grid(row=line, column=5, **pad)
        self.more = ttk.Button(parent, text="•••", style="More.Tunnel.TButton", command=self.open_menu)
        self.more.grid(row=line, column=6, padx=(px(7), app.scroll_margin), **pad)

    def open_menu(self) -> None:
        app, disp = self.app, self.disp
        menu = tk.Menu(self.more, tearoff=False)
        menu.add_command(label="Rename…", command=lambda: app.rename(disp))
        menu.add_command(label="Video address for all displays…", command=app.change_video_address)
        menu.add_command(label="Restart tunnel", command=lambda: app.restart_tunnel(disp),
                         state="normal" if app.is_active(disp) else "disabled")
        menu.add_command(label=f"Copy the address localhost:{port_for(disp)}",
                         command=lambda: app.copy(f"localhost:{port_for(disp)}"))
        menu.tk_popup(self.more.winfo_rootx(), self.more.winfo_rooty() + self.more.winfo_height())
        if sys.platform == "win32":     # elsewhere it would leave the menu open
            menu.grab_release()

    def render(self) -> tuple:
        app, disp = self.app, self.disp
        name = app.settings["names"].get(str(disp), "")
        _paint(self.name, text=name or f"Display :{disp}")
        _paint(self.port, text=(f":{disp}  ·  " if name else "") + f"Port {port_for(disp)}")

        color, text, button, enabled, error = app.describe(disp)
        if app.viewers is None:
            viewers = "Checking viewers…" if app.checking_viewers else "Viewers unavailable"
        else:
            names = ", ".join(app.viewers[disp])
            viewers = f"Viewing · {names}" if names else "No viewers"
        _paint(self.viewers, text=viewers,
               foreground=COLORS["ok" if app.viewers and app.viewers[disp] else "muted"])
        mode = app.video_mode(disp)
        if self.mode.get() != mode:
            self.mode.set(mode)
        title, _, hint = VIDEO_MODES[mode]
        _paint(self.video_button, text=title)
        route = app.media_label(disp)
        if mode == "auto":
            hint = "Wolf → VNC"
        _paint(self.route, text=route or hint, foreground=COLORS["accent" if route else "muted"])
        if route:
            text = text.removesuffix(" Screen open, compressed.").removesuffix(" Screen open.")
        _paint(self.dot, image=app.dots[color])
        tone = "error" if error else "text" if color == "idle" else color
        _paint(self.text, text=text, foreground=COLORS[tone])
        _paint(self.tunnel, text=button, state="normal" if enabled else "disabled")
        return name, text, viewers


class TunnelManagerApp:
    POLL_MS, TICK_MS = 100, 1000
    VIEWERS_MS = 5_000
    START_TIME = 15             # seconds a screen may take to show its window
    OTHER_TUNNELS = ("putty", "ssh", "rustdesk")    # they open tunnels too, but are not ours to close

    def __init__(self, master: tk.Tk, settings: Settings | None = None):
        self.master = master
        self.settings = settings or Settings()
        self.job = system.ChildJob()
        self.route = Route(self.job)
        self.route.settings = self.settings
        self.route.use_rustdesk = self.settings["use_rustdesk"]
        self.events: queue.Queue = queue.Queue()
        self.sessions: dict[int, Session] = {}
        self.status = {d: Status(CLOSED) for d in DISPLAYS}
        self.viewers: dict[int, tuple[str, ...]] | None = None
        self.checking_viewers = self.viewers_failed = False
        self.viewer_thread = None
        self.refused_viewer_key = None
        self.port_scan = None
        self.port_generation = 0
        self.foreign: dict[int, int] = {}           # display -> PID of whoever holds its port
        self.screens: dict[int, Screen] = {}        # display -> its open window
        self.open_next: dict[int, Screen | None] = {}   # screens to open with the tunnel -> the one they replace
        self.to_reopen: set[int] = set()            # displays whose screen has to change speed or compression
        self.start_queue: list[int] = []            # displays queued by "Open all tunnels"
        self.key_waiting: list[int] = []            # displays held by the fingerprint question
        self.key_dialog_open = False
        self.password_waiting: list[int] = []       # displays held by the password question
        self.password_open = False
        self.user_open = False
        self.login_waiting: list[int] = []          # displays held by the RustDesk sign-in
        self.login_open = False                     # the question is open, or the user is signing in
        self.login_thread: threading.Thread | None = None
        self.log_lines: deque[str] = deque(maxlen=1000)
        self.log_open = False
        self.setup: SetupWindow | None = None
        self.closing = False
        self.updating = False
        self.installation = None

        master.title(APP_NAME)
        self.icon = make_icon(master, COLORS)
        master.iconphoto(True, self.icon)
        apply_style(master)
        self.scale = master.winfo_fpixels("1i") / 96
        self.compact = master.winfo_screenwidth() < self.px(940) or master.winfo_screenheight() < self.px(740)
        self.dots = {name: _display_icon(master, self.px(30 if self.compact else 36), name)
                     for name in ("idle", "ok", "busy", "error")}
        self.timers = {}
        self._build()
        self.scan_ports()
        self.render()
        self._restore_window()
        # A toplevel bind would also deliver every child Configure event to
        # Python while resizing. Give the window itself a separate bind tag.
        tag = "ManagerWindow"
        master.bindtags((tag, *master.bindtags()))
        master.bind_class(tag, "<Configure>", self._window_moved)
        master.protocol("WM_DELETE_WINDOW", self.quit)
        master.update()             # all drawn: on Linux the desktop may now ask to open its keyring
        self._find_server()
        self._repeat("pump", self.POLL_MS, self._pump)
        self._repeat("tick", self.TICK_MS, self._poll_ports)
        self._repeat("viewers", self.VIEWERS_MS, self._refresh_viewers)
        self._later("check_viewers", 1000, self._refresh_viewers)
        self._later("check_updates", 500, lambda: self.check_updates(manual=False))
        if missing_tools(self.settings) or not SERVER.host:
            master.after(200, self.open_setup)

    def _repeat(self, name: str, ms: int, action) -> None:
        """Repeat an action as long as the window is open, even if it fails once."""
        def run():
            self.timers[name] = self.master.after(ms, run)
            action()
        self.timers[name] = self.master.after(ms, run)

    def px(self, n: float) -> int:
        return max(1, round(n * self.scale))

    # ── building ──
    def _build(self) -> None:
        px = self.px
        gap = px(10 if self.compact else 16)
        outer = ttk.Frame(self.master, padding=gap)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        head = ttk.Frame(outer)
        head.grid(row=0, column=0, sticky="ew", pady=(0, gap))
        head.columnconfigure(0, weight=1)
        title = ttk.Frame(head)
        title.grid(row=0, column=0, sticky="w")
        self.brand = _display_icon(self.master, px(36))
        ttk.Label(title, image=self.brand).pack(side="left", padx=(0, px(8)))
        ttk.Label(title, text=APP_NAME, style="Title.TLabel").pack(side="left")
        ttk.Label(title, text=f"v{updater.VERSION}", style="Version.TLabel").pack(side="left", padx=px(10))
        account = self.account = ttk.Frame(head)
        account.rowconfigure(0, minsize=px(28))
        account.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(px(4), 0))
        account.columnconfigure(2, weight=1)
        ttk.Label(account, text="User", style="Muted.TLabel").grid(row=0, column=0, padx=(0, px(6)))
        self.user_button = ttk.Menubutton(account)
        self.user_button.grid(row=0, column=1)
        self.user_menu = tk.Menu(self.user_button, tearoff=False, postcommand=self._fill_user_menu)
        self.user_button.configure(menu=self.user_menu)
        self.user_var = tk.StringVar(self.master)
        self.address = ttk.Label(account, style="Muted.TLabel", width=1, wraplength=px(460))
        self.address.grid(row=0, column=2, sticky="ew", padx=(px(6), 0))
        self.tail_button = ttk.Button(account, text="Tailscale…", command=self.open_tailnet)
        self.tail_button.grid(row=0, column=3, padx=(px(8), 0))
        self.rustdesk_var = tk.BooleanVar(value=self.route.use_rustdesk)
        self.rustdesk_option = ttk.Checkbutton(account, text="RustDesk backup", variable=self.rustdesk_var,
                                               command=self._rustdesk_changed)
        self.rustdesk_option.grid(row=0, column=4, padx=(px(8), 0))
        self.rustdesk_available = None
        self.update_button = ttk.Button(head, text="Update…", width=14, style="Action.TButton", command=self.check_updates)
        self.update_button.grid(row=0, column=1, sticky="ns", padx=(px(8), 0))
        self.rustdesk_button = ttk.Button(head, width=14, style="Action.TButton", command=self.toggle_rustdesk)
        self.rustdesk_button.grid(row=0, column=2, sticky="ns", padx=(px(8), 0))
        self.programs_button = ttk.Button(head, text="Required programs…", style="Action.TButton",
                                          command=self.open_setup)
        self.programs_button.grid(row=0, column=3, sticky="ns", padx=(px(8), 0))

        # Place progress over the account strip. No row gets inserted or
        # removed, even if a download starts during a resize.
        self.last_progress = None
        self.update_panel = ttk.Frame(account, style="Card.TFrame", padding=(px(8), 0))
        self.update_panel.columnconfigure(0, weight=1)
        self.update_panel.rowconfigure(0, weight=1)
        self.update_status = ttk.Label(self.update_panel, style="Card.TLabel", width=1)
        self.update_status.grid(row=0, column=0, sticky="ew")
        self.update_bar = ttk.Progressbar(self.update_panel, mode="determinate", length=px(180))
        self.update_bar.grid(row=0, column=1, padx=px(14))
        self.cancel_button = ttk.Button(self.update_panel, text="Cancel", padding=(px(10), 0),
                                        command=self.cancel_update)
        self.cancel_button.grid(row=0, column=2, sticky="ns", pady=px(2))

        actions = ttk.Frame(outer)
        actions.grid(row=1, column=0, sticky="ew", pady=(0, px(8)))
        actions.columnconfigure(1, weight=1)
        ttk.Label(actions, text="Displays", style="Section.TLabel").grid(row=0, column=0)
        self.tunnel_count = ttk.Label(actions, style="Muted.TLabel")
        self.tunnel_count.grid(row=0, column=1, sticky="w", padx=px(10))
        self.auto_var = tk.BooleanVar(value=self.settings["auto_reconnect"])
        ttk.Checkbutton(actions, text="Auto reconnect", variable=self.auto_var,
                        command=self._auto_reconnect_changed).grid(row=0, column=2, padx=gap)
        self.start_all_button = ttk.Button(actions, text="Open all tunnels", style="Action.TButton",
                                           command=self.start_all)
        self.start_all_button.grid(row=0, column=3)
        self.stop_all_button = ttk.Button(actions, text="Close all tunnels", style="Action.TButton",
                                          command=self.stop_all)
        self.stop_all_button.grid(row=0, column=4, padx=(px(8), 0))
        self._display_table(outer)

        video = ttk.Frame(outer)
        video.grid(row=3, column=0, sticky="ew", pady=(gap, 0))
        video.columnconfigure(0, weight=4)
        video.columnconfigure(1, weight=3)
        transport = ttk.Frame(video)
        transport.grid(row=0, column=0, sticky="new", padx=(0, gap))
        speed = ttk.Frame(video)
        speed.grid(row=0, column=1, sticky="new")

        ttk.Label(transport, text="Video mode", style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, px(6)))
        self.all_button, self.all_menu, self.all_mode = video_menu(transport, self.set_mode)
        self.all_button.configure(text="Set all displays", width=15)
        self.all_button.grid(row=1, column=0, sticky="nsw")
        transport.columnconfigure(1, weight=1)
        self.transport_note = ttk.Label(transport, style="Muted.TLabel", width=1, wraplength=px(270))
        self.transport_note.grid(row=1, column=1, sticky="ew", padx=(px(12), 0))

        chosen = self.settings["profile"]
        self.speed_var = tk.StringVar(value=chosen if chosen in PROFILES else "slow")
        self.speed_buttons = {}
        ttk.Label(speed, text="Line speed", style="Section.TLabel").grid(
            row=0, column=0, columnspan=len(PROFILES), sticky="w", pady=(0, px(6)))
        self.speed_note = ttk.Label(speed, style="Muted.TLabel")
        self.speed_note.grid(row=0, column=0, columnspan=len(PROFILES), sticky="e", pady=(0, px(6)))
        for i, (key, profile) in enumerate(PROFILES.items()):
            speed.columnconfigure(i, weight=1)
            item = ttk.Radiobutton(speed, text=profile.title, variable=self.speed_var, value=key,
                                   style="Choice.Toolbutton", command=self._speed_chosen)
            item.grid(row=1, column=i, sticky="ew", padx=(px(5) if i else 0, 0))
            self.speed_buttons[key] = item

        viewer = ttk.Frame(outer)
        viewer.grid(row=4, column=0, sticky="ew", pady=(gap, 0))
        viewer.columnconfigure(1, weight=1)
        ttk.Separator(viewer).grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, px(8)))
        ttk.Label(viewer, text="Viewer", style="Section.TLabel").grid(row=1, column=0, sticky="w")
        self.controls_button = ttk.Button(viewer, text="Full screen controls…", style="Action.TButton",
                                          command=self.open_controls)
        self.controls_button.grid(row=1, column=2, padx=(0, px(8)))
        self.log_button = ttk.Button(viewer, text="Show log", style="Action.TButton", width=9, command=self.toggle_log)
        self.log_button.grid(row=1, column=3)
        options = ttk.Frame(viewer)
        options.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(px(7), 0))
        columns = 3 if self.compact else 5

        def option(widget, index):
            row, col = divmod(index, columns)
            options.columnconfigure(col, weight=1)
            widget.grid(row=row, column=col, sticky="w", padx=(0, px(6)))

        self.view_only_var = tk.BooleanVar(value=self.settings["view_only"])
        self.fullscreen_var = tk.BooleanVar(value=self.settings["fullscreen"])
        self.fit_var = tk.BooleanVar(value=self.settings["fit"])
        for i, (text, key, var) in enumerate((("View only", "view_only", self.view_only_var),
                                              ("Full screen", "fullscreen", self.fullscreen_var),
                                              ("Fit to monitor", "fit", self.fit_var))):
            option(ttk.Checkbutton(options, text=text, variable=var,
                                   command=lambda key=key, var=var: self._save(key, var.get())), i)
        self.cursor_var = tk.BooleanVar(value=self.settings["show_remote_cursor"])
        self.cursor_button = ttk.Checkbutton(options, text="Show remote cursor",
                                             variable=self.cursor_var, command=self._cursor_changed)
        option(self.cursor_button, 3)
        self.independent_var = tk.BooleanVar(value=self.settings["independent_pointers"])
        self.independent_button = ttk.Checkbutton(options, text="Independent pointers",
                                                  variable=self.independent_var, command=self._independent_changed)
        option(self.independent_button, 4)
        self._cursor_state()

        self.log_frame = ttk.Frame(outer)
        self.log_frame.columnconfigure(0, weight=1)
        self.log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(self.log_frame, height=11, width=40, wrap="word", state="disabled",
                                font=system.font(9, fixed=True), relief="flat", bg=COLORS["field"],
                                selectbackground=COLORS["accent"], selectforeground=COLORS["on_accent"],
                                fg=COLORS["text"], highlightthickness=1,
                                highlightbackground=COLORS["line"], padx=px(8), pady=px(6))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self.log_frame, command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)
        ttk.Button(self.log_frame, text="Copy log",
                   command=lambda: self.copy("\n".join(self.log_lines))
                   ).grid(row=1, column=0, sticky="w", pady=(px(6), 0))
        outer.rowconfigure(5, weight=1)

        self.shown = None
        self.wrap_width = None
        self.measure_pending = False
        self.rustdesk_visible = None

    def _display_table(self, outer):
        """Only the display list scrolls. Its toolbar and viewer controls remain in reach."""
        px = self.px
        border = ttk.Frame(outer, style="Border.TFrame")
        border.grid(row=2, column=0, sticky="nsew")
        width = min(px(850 if self.compact else 920), self.master.winfo_screenwidth() - px(56))
        canvas = self.table_canvas = tk.Canvas(border, width=width, height=px(260), highlightthickness=0,
                                                bd=0, background=COLORS["card"], yscrollincrement=1)
        self.table_width = width
        border.configure(width=width+2, height=px(260)+2)
        canvas.place(x=1, y=1, relwidth=1, relheight=1, width=-2, height=-2)
        vertical = ttk.Scrollbar(border, orient="vertical", command=canvas.yview)
        horizontal = ttk.Scrollbar(border, orient="horizontal", command=canvas.xview)
        # Keep a gutter beside the last button. The scrollbar overlays only
        # this gutter, so toggling it never changes the text wrapping.
        self.scroll_margin = max(px(18), vertical.winfo_reqwidth() + px(4))
        canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        card = self.table = ttk.Frame(canvas, style="Card.TFrame")
        inside = canvas.create_window(0, 0, window=card, anchor="nw")
        card.columnconfigure(1, weight=1, minsize=px(128))
        card.columnconfigure(2, weight=3, minsize=px(154 if self.compact else 220))
        card.columnconfigure(3, minsize=px(112))
        for column, title in ((0, "Display"), (2, "Status and viewers"), (3, "Video mode"),
                              (4, "SSH tunnel"), (5, "Screen")):
            ttk.Label(card, text=title, style="Heading.TLabel").grid(
                row=0, column=column, columnspan=2 if column == 0 else 1,
                sticky="w" if column < 3 else "", padx=(px(14) if not column else 0, 0), pady=px(7))
        self.rows = {d: Row(self, card, i, d) for i, d in enumerate(DISPLAYS)}
        for i in range(len(DISPLAYS)):
            card.rowconfigure(i * 2 + 2, weight=1)

        # Scrollbars live inside a fixed viewport. Changing their visibility
        # must not resize the top-level window or trigger a new layout cycle.
        layout = None
        queued = False
        vx, hy = vertical.winfo_reqwidth(), horizontal.winfo_reqheight()

        def request_resize(_):
            nonlocal queued
            if not queued:
                queued = True
                self.master.after_idle(resize)

        def resize():
            nonlocal layout, queued
            queued = False
            w, h = border.winfo_width() - 2, border.winfo_height() - 2
            if min(w, h) <= 1:
                return
            rw, rh = card.winfo_reqwidth(), card.winfo_reqheight()
            show_v, show_h = rh > h, rw > w
            show_v = show_v or (show_h and rh > h - hy)
            width, height = max(w, rw), max(h - hy * show_h, rh)
            if layout == (width, height, show_v, show_h):
                return
            unchanged_bars = layout and layout[2:] == (show_v, show_h)
            layout = (width, height, show_v, show_h)
            canvas.itemconfigure(inside, width=width, height=height)
            canvas.configure(scrollregion=(0, 0, width, height))
            if unchanged_bars:
                return
            if show_v:
                vertical.place(relx=1, x=-1, y=1, relheight=1, height=-2-hy*show_h, anchor="ne")
            else:
                vertical.place_forget()
                canvas.yview_moveto(0)
            if show_h:
                horizontal.place(x=1, rely=1, y=-1, relwidth=1, width=-2-vx*show_v, anchor="sw")
            else:
                horizontal.place_forget()
                canvas.xview_moveto(0)
            canvas.place_configure(height=-2-hy*show_h)

        def scroll(event):
            if layout and layout[2] and str(event.widget).startswith(str(canvas)):
                up = event.num == 4 or event.delta > 0
                canvas.yview_scroll(-px(42) if up else px(42), "units")

        def reveal(event):
            widget = event.widget
            if str(widget).startswith(str(card)):
                x = widget.winfo_rootx() - canvas.winfo_rootx()
                y = widget.winfo_rooty() - canvas.winfo_rooty()
                dx = min(0, x) + max(0, x + widget.winfo_width() - canvas.winfo_width())
                dy = min(0, y) + max(0, y + widget.winfo_height() - canvas.winfo_height())
                if dx and layout and layout[3]:
                    canvas.xview_moveto((canvas.canvasx(0) + dx) / card.winfo_width())
                if dy and layout and layout[2]:
                    canvas.yview_moveto((canvas.canvasy(0) + dy) / card.winfo_height())

        self._resize_table = resize
        border.bind("<Configure>", request_resize)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.master.bind(sequence, scroll, add="+")
        self.master.bind("<FocusIn>", reveal, add="+")

    def _measure_after_layout(self):
        # Let Tk finish allocating the labels before consulting their requested
        # heights. Many status changes can share one measurement.
        if self.measure_pending:
            return
        self.measure_pending = True

        def measure():
            self.measure_pending = False
            if self.table.winfo_reqheight() != self.measured_height:
                self._fit()
            else:
                self._resize_table()

        self.timers["measure"] = self.master.after(40, measure)

    def _wrap_columns(self):
        # Text wrapping can change row height. Do this once the drag settles,
        # instead of binding a separate Python callback to every moving label.
        labels = [self.address, self.transport_note]
        for row in self.rows.values():
            labels.extend((row.name, row.port, row.text, row.viewers))
        changed = False
        for widget in labels:
            width = max(widget.winfo_width() - 4, 48)
            if str(widget.cget("wraplength")) != str(width):
                widget.configure(wraplength=width)
                changed = True
        if changed:
            self._measure_after_layout()

    def _fit(self) -> None:
        """Fit the list to its content, leaving room for the log on short monitors."""
        outer = self.log_frame.master
        outer.rowconfigure(2, weight=0 if self.log_open else 1)
        outer.rowconfigure(5, weight=1 if self.log_open else 0)
        self.master.update_idletasks()
        # The border is the only gridded element. Its two pixels are outside
        # the canvas and must be counted exactly once, including at high DPI.
        border = self.table_canvas.master
        fixed = self.master.winfo_reqheight() - border.winfo_reqheight() + 2
        if self.log_open:
            fixed -= self.log_frame.winfo_reqheight() - self.px(140)
        available = max(self.px(100), self.master.winfo_screenheight() - self.px(84) - fixed)
        self.measured_height = self.table.winfo_reqheight()
        height = min(available, self.measured_height)
        width = min(max(self.table_width, self.table.winfo_reqwidth()),
                    self.master.winfo_screenwidth() - self.px(56))
        border.configure(width=width+2, height=height+2)
        self.master.update_idletasks()
        self._resize_table()
        self.master.minsize(self.master.winfo_reqwidth(), fixed + min(height, self.px(115)))

    def _save(self, key: str, value) -> None:
        before = self.settings.problem
        self.settings[key] = value
        if self.settings.problem and self.settings.problem != before:
            self.log(f"the settings could not be saved: {self.settings.problem}")

    def _later(self, name: str, ms: int, action) -> None:
        """Do it in a moment, once, however many times it is asked in the meantime."""
        if name in self.timers:
            self.master.after_cancel(self.timers[name])
        self.timers[name] = self.master.after(ms, action)

    # ── place of the window ──
    def _window_moved(self, event) -> None:
        if event.width != self.wrap_width:
            self.wrap_width = event.width
            self._later("wrap", 95, self._wrap_columns)
        self._later("window", 800, self._save_window)

    def _save_window(self) -> None:
        master, saved = self.master, {**self.settings["window"], "log": self.log_open}
        state = window_state(master)
        if state in ("normal", "zoomed"):
            saved["zoomed"] = state == "zoomed"
        if state == "normal":
            size, place = re.fullmatch(r"(\d+x\d+)(.*)", master.geometry()).groups()
            low = master.minsize()
            natural = (max(master.winfo_reqwidth(), low[0]), max(master.winfo_reqheight(), low[1]))
            # A size nobody chose is not kept: the window goes on fitting what it has to show.
            saved["place"], saved["size"] = place, "" if size == "%dx%d" % natural else size
            saved["height_without_log"] = self.height_without_log if self.log_open else 0
        if saved != self.settings["window"]:
            self._save("window", saved)

    def _restore_window(self) -> None:
        """Put the window back as it was last time, unless that monitor is no longer there."""
        master, saved = self.master, self.settings["window"]
        if saved.get("log") is True:
            self.toggle_log()
            if isinstance(saved.get("height_without_log"), int) and saved["height_without_log"] > 1:
                self.height_without_log = saved["height_without_log"]
        size = re.fullmatch(r"(\d{2,5})x(\d{2,5})", str(saved.get("size", "")))
        place = re.fullmatch(r"\+(-?\d{1,6})\+(-?\d{1,6})", str(saved.get("place", "")))
        geometry = size.group() if size else ""
        if size and not self.log_open:
            # Upgrade windows saved with the previous, slightly clipped viewport.
            missing = master.winfo_reqheight() - int(size[2])
            if 0 < missing <= self.px(8):
                geometry = f"{size[1]}x{master.winfo_reqheight()}"
        if place:
            x, y = map(int, place.groups())
            if system.on_a_monitor(x + self.px(40), y, self.px(200), self.px(24)):
                geometry += place.group()
        if geometry:
            master.geometry(geometry)
        if saved.get("zoomed") is True:
            maximize(master)

    def _control_changed(self, key, value):
        cfg = controls.preferences(self.settings["controls"])
        if cfg[key] == value:
            return
        cfg[key] = value
        self._save("controls", cfg)
        # Existing built-in viewers watch their settings file. Only a separate
        # TightVNC process must be replaced to gain the local controls.
        if TIGHTVNC and builtin_viewer(self.settings, False):
            external = [d for d, screen in self.screens.items() if not screen.internal and self._screen(d)]
            if external:
                self._reopen(external)

    def open_controls(self):
        dialog = tk.Toplevel(self.master)
        dialog.title("Full screen controls")
        dialog.transient(self.master)
        dialog.resizable(False, False)
        dialog.configure(bg=COLORS["bg"])
        px = self.px
        box = ttk.Frame(dialog, padding=px(18))
        box.pack(fill="both", expand=True)
        box.columnconfigure(1, weight=1)
        cfg = controls.preferences(self.settings["controls"])
        ttk.Label(box, text="Full screen controls", style="Title.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, px(14)))
        shortcut = tk.StringVar(dialog, cfg["shortcut"])
        enabled = tk.BooleanVar(dialog, cfg["enabled"])
        auto = tk.BooleanVar(dialog, cfg["auto_hide"])
        size = tk.StringVar(dialog, str(cfg["size"]) + "%")

        percent = tk.StringVar(dialog, str(cfg["opacity"]) + "%")
        hint = tk.StringVar(dialog)
        listening = False

        def finish(value=None):
            nonlocal listening
            listening = False
            if value:
                self._control_changed("shortcut", value)
                shortcut.set(value)
            record.configure(text="Change shortcut")
            hint.set("Applies to the focused viewer. Changes are saved automatically.")

        def capture():
            nonlocal listening
            if listening:
                finish()
                return
            listening = True
            record.configure(text="Cancel recording")
            record.focus_set()
            hint.set("Press a combination with Ctrl or Alt, a function key, or Esc.")

        def keypress(event):
            if not listening:
                return
            value = controls.capture_key(event.keysym, event.state)
            if value:
                finish(value)
            elif not event.keysym.startswith(("Control", "Shift", "Alt")):
                hint.set("Choose another shortcut. Try Ctrl+Shift+F, F11 or Esc.")
            return "break"

        def change_opacity(raw):
            value = int(round(float(raw)))
            percent.set(str(value) + "%")
            self._control_changed("opacity", value)

        def reset():
            try:
                for display in DISPLAYS:
                    controls.position_file(self.settings.path, display).unlink(missing_ok=True)
            except OSError:
                messagebox.showerror(APP_NAME, "Could not reset all toolbar positions.", parent=dialog)
            else:
                hint.set("Toolbar positions reset to the bottom right.")

        def toolbar_changed():
            self._control_changed("enabled", enabled.get())
            for widget in (hide, slider, sizes):
                widget.state(["!disabled" if enabled.get() else "disabled"])

        ttk.Label(box, textvariable=shortcut, style="Name.TLabel", padding=px(8), width=18).grid(
            row=1, column=0, sticky="ew", padx=(0, px(8)))
        record = ttk.Button(box, command=capture, width=17)
        record.grid(row=1, column=1, padx=px(4))
        record.bind("<KeyPress>", keypress)
        record.bind("<FocusOut>", lambda e: finish() if listening else None)
        ttk.Button(box, text="Default", command=lambda: finish(controls.DEFAULT_KEY)).grid(
            row=1, column=2, sticky="e")
        finish()
        ttk.Label(box, textvariable=hint, style="Muted.TLabel").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(px(7), px(14)))
        ttk.Checkbutton(box, text="Show floating toolbar", variable=enabled, command=toolbar_changed).grid(
            row=3, column=0, columnspan=3, sticky="w")
        hide = ttk.Checkbutton(box, text="Collapse to a small button after 2 seconds", variable=auto,
                               command=lambda: self._control_changed("auto_hide", auto.get()))
        hide.grid(row=4, column=0, columnspan=3, sticky="w", pady=px(8))
        ttk.Label(box, text="Toolbar opacity").grid(row=5, column=0, sticky="w")
        slider = ttk.Scale(box, from_=20, to=100, orient="horizontal", value=cfg["opacity"],
                           command=change_opacity, length=px(170))
        slider.grid(row=5, column=1, sticky="ew", padx=px(8))
        ttk.Label(box, textvariable=percent, width=5, anchor="e").grid(row=5, column=2, sticky="e")
        ttk.Label(box, text="Toolbar size").grid(row=6, column=0, sticky="w")
        sizes = ttk.Combobox(box, values=[f"{v}%" for v in controls.SIZES], state="readonly",
                            textvariable=size, width=8)
        sizes.grid(row=6, column=1, padx=px(8), pady=px(8), sticky="w")
        sizes.bind("<<ComboboxSelected>>", lambda e: self._control_changed("size", int(size.get()[:-1])))
        toolbar_changed()
        note = "Drag the dotted grip to move the toolbar. Each display remembers its position."
        if TIGHTVNC:
            note += " To open standard VNC in TightVNC, hide the toolbar and use the default shortcut with both pointer options off."
        ttk.Label(box, text=note, style="Muted.TLabel", wraplength=px(435)).grid(
            row=7, column=0, columnspan=3, pady=(px(2), px(14)), sticky="w")
        ttk.Button(box, text="Reset toolbar positions", command=reset).grid(
            row=8, column=0, columnspan=2, sticky="w")
        ttk.Button(box, text="Done", style="Primary.TButton", command=dialog.destroy).grid(
            row=8, column=2, sticky="e")
        make_modal(dialog)

    def _choose_tailnet(self, value, enroll=None):
        if not SERVER.host:
            raise ValueError("Choose a connection file in Required programs first.")
        if value and not tailnet.valid(value):
            raise ValueError("Choose a Tailscale device, its IPv4 address or its MagicDNS name.")
        if enroll is None:
            enroll = SERVER.tailscale_enroll
        if value != SERVER.tailscale_host or enroll != SERVER.tailscale_enroll:
            SERVER.tailscale_host, SERVER.tailscale_enroll = value, enroll
            self._save("server", {**self.settings["server"], "tailscale_host": value, "tailscale_enroll": enroll})
        self.route.forget()
        self._reconnect()
        self.render()

    def open_tailnet(self):
        dialog = tk.Toplevel(self.master, bg=COLORS["bg"])
        dialog.title("Tailscale")
        dialog.transient(self.master)
        dialog.resizable(False, False)
        px = self.px
        box = ttk.Frame(dialog, padding=px(18))
        box.pack(fill="both", expand=True)
        box.columnconfigure(0, weight=1)
        ttk.Label(box, text="Tailscale", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        refresh = ttk.Button(box, text="Refresh", command=lambda: run(False))
        refresh.grid(row=0, column=1, padx=(0, px(8)))
        connect = ttk.Button(box, text="Connect", command=lambda: run(True))
        connect.grid(row=0, column=2, sticky="e")
        info = ttk.Label(box, style="Muted.TLabel", wraplength=px(490), width=58)
        info.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(px(12), px(18)))
        ttk.Label(box, text="Server device", style="Section.TLabel").grid(row=2, column=0, sticky="w")
        target = ttk.Combobox(box, width=48)
        target.grid(row=3, column=0, columnspan=3, sticky="ew", pady=px(6))
        automatic = "Automatic (verified SSH)"
        target.set(SERVER.tailscale_host or automatic)
        choices = {automatic: ""}
        detail = ttk.Label(box, style="Muted.TLabel", wraplength=px(490),
                           text="Choose once for all four displays. Automatic uses a matching device name "
                                "or learns the server address over verified SSH. Sign-in stays with Tailscale.")
        detail.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(0, px(16)))
        enroll = tk.BooleanVar(dialog, value=SERVER.tailscale_enroll)
        service_switch = ttk.Checkbutton(box, text="Use built-in Tailscale with server registration",
                                         variable=enroll, command=lambda: run(False))
        service_switch.grid(row=5, column=0, columnspan=3, sticky="w")
        ttk.Label(box, style="Muted.TLabel", wraplength=px(490),
                  text="No personal Tailscale login needed. The first connection uses verified SSH "
                       "to register the VTM service. Your system VPN stays separate.").grid(
            row=6, column=0, columnspan=3, sticky="ew", pady=(px(4), px(14)))
        joining = False
        current = None
        results = queue.Queue()
        network = self.route.network

        def run(join):
            nonlocal joining
            if enroll.get():
                target.configure(state="disabled")
                live = network.link and network.proc and network.proc.poll() is None
                connect.configure(text="Check path", state="normal" if live else "disabled")
                if not live:
                    info.configure(text="The built-in connection starts when you open a tunnel. "
                                        "Keep RustDesk backup enabled for first registration.")
                elif not join:
                    info.configure(text=f"Built-in service {network.service_name} connected to {network.link.target}.")
                else:
                    refresh.configure(state="disabled")
                    connect.configure(state="disabled")
                    service_switch.configure(state="disabled")
                    info.configure(text="Checking built-in Tailscale…")
                    threading.Thread(target=lambda: results.put(network.path_check()), daemon=True).start()
                    dialog.after(75, receive)
                return
            target.configure(state="normal")
            checking = join and current and current.state == "Running"
            value = target.get().strip()
            address = ""
            if checking:
                value = choices.get(value, value)
                address = current.resolve(value) if value else self.route.peer(current)
                if not address:
                    info.configure(text="Choose a device in your Tailscale network first.")
                    return
            join = join and not checking
            service_switch.configure(state="disabled")
            if join:
                joining = True
                self.route.forget()
            connect.configure(state="disabled")
            refresh.configure(state="disabled")
            info.configure(text="Complete sign-in in your browser if prompted." if join else "Checking Tailscale…")

            def worker():
                if checking:
                    results.put(tailnet.path_check(address))
                else:
                    if join:
                        tailnet.connect()
                    results.put(tailnet.status())

            threading.Thread(target=worker, name="tailscale", daemon=True).start()
            dialog.after(75, receive)

        def receive():
            nonlocal joining, current
            try:
                status = results.get_nowait()
            except queue.Empty:
                dialog.after(125, receive)
                return
            refresh.configure(state="normal")
            connect.configure(state="normal")
            service_switch.configure(state="normal")
            if isinstance(status, str):
                info.configure(text=status)
                return
            current = status
            online = status.state == "Running"
            connect.configure(text="Check path" if online else "Download" if status.state == "Missing" else "Connect")
            value = choices.get(target.get(), target.get())
            choices.clear()
            choices[automatic] = ""
            for dev in status.devices:
                title = dev.dns.split(".")[0] or dev.host or "Device"
                choices[f"{title}  ·  {dev.ip}"] = dev.ip
            target.configure(values=list(choices))
            target.set(next((name for name, ip in choices.items() if ip == value), value))
            if online:
                address = self.route.peer(status)
                text = (f"Connected to Tailscale. Server device found at {address}." if address else
                        "Connected to Tailscale. Choose the server device below to use UDP on the first connection.")
            elif status.state == "Missing":
                text = "Install Tailscale on this computer, sign in, then click Refresh."
            elif status.state == "NeedsMachineAuth":
                text = "Your Tailscale administrator needs to approve this device."
            elif joining:
                text = ("Open the Tailscale app and sign in, then click Refresh." if sys.platform == "win32" else
                        "Start Tailscale with sudo tailscale up in a terminal, then click Refresh.")
            else:
                text = "Tailscale is offline. Click Connect to use your system account."
            info.configure(text=text)
            joining = False

        def save():
            value = target.get().strip()
            try:
                self._choose_tailnet(choices.get(value, value), enroll.get())
            except ValueError as exc:
                messagebox.showerror("Tailscale", str(exc), parent=dialog)
                return
            dialog.destroy()

        ttk.Button(box, text="Cancel", command=dialog.destroy).grid(row=7, column=0, sticky="w")
        title = "Save and reconnect" if any(self.is_active(d) for d in DISPLAYS) else "Save"
        ttk.Button(box, text=title, style="Action.TButton", command=save).grid(row=7, column=1, columnspan=2, sticky="e")
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        make_modal(dialog)
        run(False)

    def _rustdesk_changed(self) -> None:
        value = self.rustdesk_var.get()
        self.route.use_rustdesk = value
        self._save("use_rustdesk", value)
        self.route.forget()
        self._reconnect()
        self.render()

    def _auto_reconnect_changed(self) -> None:
        self._save("auto_reconnect", self.auto_var.get())
        if not self.auto_var.get():
            for disp, st in self.status.items():
                if st.state == WAITING:
                    self.close_tunnel(disp)
                    self.status[disp] = Status(FAILED, detail=st.detail)
            self.render()

    def _cursor_changed(self) -> None:
        on = self.cursor_var.get()
        if on and media.FROZEN and video_libraries_missing():
            self.cursor_var.set(False)
            messagebox.showerror(APP_NAME, "The remote cursor needs the built-in viewer.\n\n"
                                 f"{system.PIP} install av pygame-ce", parent=self.master)
            return
        self._save("show_remote_cursor", on)
        self._reopen(d for d in DISPLAYS if self._screen(d))

    def _cursor_state(self) -> None:
        separate = self.settings["independent_pointers"]
        self.cursor_var.set(not separate and self.settings["show_remote_cursor"])
        self.cursor_button.state(["disabled" if separate else "!disabled"])

    def _independent_changed(self) -> None:
        on = self.independent_var.get()
        displays = [d for d in DISPLAYS if self._screen(d)]
        if on and media.FROZEN and video_libraries_missing():
            self.independent_var.set(False)
            messagebox.showerror(APP_NAME, "Independent pointers need the built-in viewer.\n\n"
                                 f"{system.PIP} install av pygame-ce", parent=self.master)
            return
        if on and any(d not in self.sessions for d in displays):
            self.independent_var.set(False)
            self._need_own_tunnel()
            return
        self._save("independent_pointers", on)
        self._cursor_state()
        self._reopen(displays)

    def _need_own_tunnel(self) -> None:
        messagebox.showerror(APP_NAME, "Independent pointers need SSH. Close the external tunnel and open "
                             "the display here, or turn off Independent pointers.", parent=self.master)

    def video_mode(self, disp: int) -> str:
        # Keep the pre-3.0.1 preferences readable in both directions.
        if not self.compressed(disp):
            return "raw"
        return self.settings["screen_modes"].get(str(disp), self.settings["transport"])

    def set_mode(self, mode: str, disp: int | None = None) -> None:
        if mode not in VIDEO_MODES:
            return
        targets = DISPLAYS if disp is None else [disp]
        changed = [d for d in targets if self.video_mode(d) != mode]
        running = [d for d in changed if self._screen(d)]
        if mode != "raw" and any(d in self.foreign for d in running):
            self._need_own_tunnel()
            self.render()
            return
        modes = self.settings["screen_modes"].copy()
        if disp is None and mode != "raw":
            self.settings.data["transport"] = mode
            modes.clear()
        elif disp is not None and mode != "raw":
            if mode == self.settings["transport"]:
                modes.pop(str(disp), None)
            else:
                modes[str(disp)] = mode
        self.settings.data["screen_modes"] = modes
        enabled = self.settings["compression"].copy()
        enabled.update({str(d): mode != "raw" for d in targets})
        self._save("compression", enabled)
        self.render()
        if running:
            self._reopen(running)

    def _video_summary(self) -> None:
        modes = {self.video_mode(d) for d in DISPLAYS}
        selected = next(iter(modes)) if len(modes) == 1 else ""
        if selected != self.all_mode.get():
            self.all_mode.set(selected)
        via_rd = bool(SERVER.rustdesk_id and self.route.use_rustdesk)
        note = {"auto": "Tailscale UDP, then SSH if needed." if via_rd else "Wolf, VNC over UDP, then SSH.",
                "wolf": "Wolf over Tailscale or RustDesk." if via_rd else "Wolf with no automatic fallback.",
                "udp": "Direct UDP video, then SSH if blocked.",
                "legacy": "VNC with H.265 video over SSH.",
                "raw": "Classic VNC without H.265.",
                "": "Video modes vary by display."}
        _paint(self.transport_note, text=note[selected])
        rate = PROFILES[self.speed_var.get()].mbit
        _paint(self.speed_note, text="" if selected == "raw" else f"H.265 · up to {rate} Mbit/s")

    def media_label(self, disp: int) -> str:
        screen = self._screen(disp)
        if not screen:
            return ""
        if not screen.internal:
            return "TightVNC"
        label = media.status(self.settings.path, disp, screen.media_id)
        if label and screen.last_media != label:
            screen.last_media = label
            self.log(f":{disp} {label}")
        if label == media.LABELS["udp-fallback"]:
            return "VNC · SSH"
        return label or "Connecting…"

    def _speed_chosen(self) -> None:
        key = self.speed_var.get()
        if key == self.settings["profile"]:
            return
        self._save("profile", key)
        self._video_summary()
        self._reopen(d for d in DISPLAYS if self._screen(d))

    def compressed(self, disp: int) -> bool:
        return self.settings["compression"].get(str(disp)) is not False     # on until it is turned off

    def _reopen(self, displays) -> None:
        """Screens read their options only when they start: close and open them, in the same place.

        The short wait lets the user change their mind without doing it each time."""
        self.to_reopen.update(displays)
        self._later("reopen", 500, self._reopen_now)

    def _reopen_now(self) -> None:
        displays, self.to_reopen = sorted(self.to_reopen), set()
        for disp in displays:
            screen = self._drop_screen(disp)
            if screen:
                self._start_screen(disp, screen)

    # ── the server's data ──
    def import_profile(self, path, parent):
        def ask(title, server):
            who = server.users[0] if title == "SSH" else server.rustdesk_id
            return simpledialog.askstring("Import connection",
                                          f"{title} password for {who} on {server.host}\n"
                                          "Only continue if you trust this connection file.",
                                          show="*", parent=parent)

        found = Server.read(path, ask)
        self.use_server(found)
        if found.tailscale_enroll and len(found.users) == 1 and self.settings.user() != found.users[0]:
            self.use_user(found.users[0])

    def _find_server(self) -> None:
        """Remembered from last time or, if not, in a file next to the program."""
        if not SERVER.recall(self.settings["server"]) and not SERVER.host and CONNECTION_FILE.is_file():
            try:
                self.import_profile(CONNECTION_FILE, self.master)
            except ValueError as exc:
                self.log(f"{CONNECTION_FILE.name}: {exc}")
        self.render()

    def use_server(self, found: Server) -> None:
        if found != SERVER:
            self.refused_viewer_key = None
            self.viewers = None
            self.stop_all()
            self.route.forget()
            SERVER.take(found)
        self._later("check_viewers", 1000, self._refresh_viewers)
        self._save("server", SERVER.to_save())      # even if it is the same: what was saved may be unreadable
        self.log("the server's data has been read from the file and saved")
        self.render()

    # ── user name ──
    def _fill_user_menu(self) -> None:
        menu, settings = self.user_menu, self.settings
        user = settings.user()
        self.user_var.set(user)
        menu.delete(0, "end")
        for name in settings.users():
            menu.add_radiobutton(label=name, value=name, variable=self.user_var,
                                 command=lambda name=name: self.use_user(name))
        menu.add_separator()
        menu.add_command(label="Add another…", command=lambda: self.ask_user(adding=True))
        if user:
            menu.add_command(label=f"Password of {user}…", command=self.change_password)
        if user and SERVER.users and user not in SERVER.users:
            menu.add_command(label=f"Remove {user}", command=lambda: self.remove_user(user))

    def ask_user(self, adding: bool = False) -> bool:
        """Ask which user name to use on the server. False if the user gives up."""
        if self.user_open:
            return False
        self.user_open = True
        try:
            name = UserWindow(self, adding).wait()
        finally:
            self.user_open = False
        if name:
            self.use_user(name)
        return bool(name)

    def use_user(self, name: str) -> None:
        settings = self.settings
        before = settings.user()
        if name not in settings.users():
            self._save("users", [*settings["users"], name])
        self._save("user", name)
        if name != before:
            self.viewers = None
            self._later("check_viewers", 1000, self._refresh_viewers)
            self.log(f"user name: {name}")
            if before:
                self._reconnect()
        self.render()

    def remove_user(self, name: str) -> None:
        self._save("users", [other for other in self.settings["users"] if other != name])
        self._forget_password(name)
        self.use_user(SERVER.users[0])

    def _reconnect(self) -> None:
        """Open the tunnels again with the new user name or password, one at a time as in `start_all`."""
        active = [d for d in DISPLAYS if self.is_active(d)]
        queued = [d for d in self.start_queue if d not in active]
        self.start_queue = []
        screens = {d: self._screen(d) or self.open_next.get(d) for d in active
                   if self._screen(d) or d in self.open_next}
        for screen in filter(None, screens.values()):
            screen.place = screen.place or system.window_place(screen.proc.pid)
        for disp in active:
            self.close_tunnel(disp)
        self.open_next.update(screens)
        self.start_queue = active + queued
        self._start_next()

    def change_video_address(self):
        if not SERVER.host:
            self.open_setup()
            return
        host = simpledialog.askstring(
            APP_NAME, "Direct video address for all displays (IP or DNS name, no port).\n"
            "Leave blank to use the SSH server name. VNC · UDP sends video directly,\n"
            "even when RustDesk carries the controls. Auto stays inside RustDesk.",
            initialvalue=SERVER.media_host, parent=self.master)
        if host is None or host.strip() == SERVER.media_host:
            return
        host = host.strip()
        if host and not HOST_NAME.fullmatch(host):
            messagebox.showerror(APP_NAME, "Enter just an IP address or host name.", parent=self.master)
            return
        SERVER.media_host = host
        self._save("server", {**self.settings["server"], "media_host": host})
        direct = ("udp",) if SERVER.rustdesk_id and self.route.use_rustdesk else ("udp", "wolf", "auto")
        self._reopen(d for d in DISPLAYS if self._screen(d) and self.video_mode(d) in direct)

    def change_password(self) -> None:
        if self._ask_new_password(f"Password of {self.settings.user()} on the server (empty for the usual one)"):
            self._reconnect()
            self.render()

    def _ask_new_password(self, question: str) -> bool:
        """Ask for the password of the chosen user and keep it. False if the user gives up."""
        user = self.settings.login()[0]
        password = simpledialog.askstring(APP_NAME, question, show="•", parent=self.master)
        if password is None:
            return False
        self._forget_password(user)
        self.refused_viewer_key = None
        if password:
            self._save("passwords", {**self.settings["passwords"], user: system.encrypt(user, password)})
        return True

    def _forget_password(self, user: str) -> None:
        passwords = dict(self.settings["passwords"])
        if user in passwords:
            system.forget(user, passwords.pop(user))
            self._save("passwords", passwords)

    def _ask_password(self) -> None:
        """The server refused the user name or the password."""
        if self.password_open:
            return
        self.password_open = True
        user = self.settings.login()[0]
        try:
            given = self._ask_new_password(
                f"The server refuses {user} with this password.\n\n"
                f"If {user} has a password of its own, type it here. {system.PASSWORD_KEPT}, and only\n"
                "your account on this PC can read it.\n\n"
                "If the user name is wrong, press Cancel and choose another at the top of the window.")
        finally:
            self.password_open = False
        waiting, self.password_waiting = self.password_waiting, []
        if given:
            self.start_queue = waiting + [d for d in self.start_queue if d not in waiting]
            self._start_next()
        else:
            self.start_queue.clear()
            for disp in waiting:
                self.open_next.pop(disp, None)
        self.render()

    # ── GitHub updates ──
    def check_updates(self, manual=True) -> None:
        if not self.updating:
            self._update_worker(manual)

    def _update_worker(self, manual, update=None) -> None:
        job = updater.UpdateJob(update)
        self.updating = job
        self.update_button.configure(text="Downloading…" if update else "Checking…", state="disabled")
        threading.Thread(target=job.run, daemon=True, name="github-update").start()
        self._poll_update(job, manual)

    def _show_progress(self, text, received=0, total=0):
        progress = (text, received, total)
        if progress == self.last_progress:
            return
        if self.last_progress is None:
            self.update_panel.place(x=0, y=0, relwidth=1, relheight=1)
            self.update_panel.lift()
        self.last_progress = progress
        bar = self.update_bar
        if total:
            if str(bar["mode"]) != "determinate":
                bar.stop()
                bar.configure(mode="determinate")
            bar.configure(value=received, maximum=total)
            text += f"  {received * 100 // total}%   ·   {received / 1e6:.1f} / {total / 1e6:.1f} MB"
        else:
            if received:
                text += f"  {received / 1e6:.1f} MB"
            if str(bar["mode"]) != "indeterminate":
                bar.configure(mode="indeterminate", maximum=100, value=0)
                bar.start(80)
        self.update_status.configure(text=text)

    def _hide_progress(self):
        if self.last_progress is not None:
            self.last_progress = None
            self.update_bar.stop()
            self.update_bar.configure(mode="determinate", value=0, maximum=100)
            self.update_panel.place_forget()

    def cancel_update(self):
        if self.updating:
            self.updating.cancel()
            self.updating = False
            self._hide_progress()
            self.update_button.configure(state="normal", text="Update…")
            self.log("Update cancelled. The installed version is unchanged.")

    def _poll_update(self, job, manual):
        if self.closing or self.updating is not job:
            return
        if job.done.is_set():
            # A setup or login window can hold the grab. Never keep a finished
            # download behind a modal window with a disabled button indefinitely.
            needs_dialog = manual or (job.result is not None and
                                      self.settings["skip_version"] != job.result.version)
            if not needs_dialog or not self.master.tk.call("grab", "current", self.master._w):
                self._hide_progress()
                self._update_ready(manual, job.result, job.error)
                return
            if job.status[0] != "Close the other dialog to continue.":
                job.report("Close the other dialog to continue.", timeout=60)
            if job.timed_out():
                self.cancel_update()
                self.update_button.configure(text="Update · Retry…")
                return
            self._show_progress(*job.status[:3])
        elif job.timed_out():
            job.cancel()
            self._hide_progress()
            self._update_ready(manual, None, "Update timed out. Check the connection and try again.")
            return
        elif manual:
            self._show_progress(*job.status[:3])
        self._later("update_progress", 125, lambda: self._poll_update(job, manual))

    def _update_ready(self, manual, result, error) -> None:
        if self.closing:
            if isinstance(result, updater.Installation):
                result.discard()
            return
        self.updating = False
        self.update_button.configure(state="normal", text="Update…")
        if error:
            self.log(error)
            self.update_button.configure(text="Update · Retry…")
            if manual:
                messagebox.showerror("GitHub updates", error, parent=self.master)
        elif isinstance(result, updater.Installation):
            self.installation = result
            self.quit()
            if not self.closing:
                self.installation = None
                result.discard()
        elif result is None:
            if manual:
                messagebox.showinfo(APP_NAME, f"Version {updater.VERSION} is up to date.", parent=self.master)
        elif manual or self.settings["skip_version"] != result.version:
            choice = self._ask_update(result.version)
            if choice == "skip":
                self._save("skip_version", result.version)
            elif choice == "install":
                self._update_worker(True, result)

    def _ask_update(self, version) -> str:
        dialog = tk.Toplevel(self.master, bg=COLORS["bg"])
        dialog.title("GitHub update")
        dialog.transient(self.master)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=self.px(18))
        body.pack()
        ttk.Label(body, text=f"Version {version} is available", style="Title.TLabel").pack(anchor="w")
        ttk.Label(body, text=f"Installed version {updater.VERSION}. Installing restarts the program "
                             "and keeps your settings.", wraplength=self.px(420)).pack(anchor="w", pady=self.px(12))
        actions = ttk.Frame(body)
        actions.pack(fill="x")
        answer = "later"

        def choose(value):
            nonlocal answer
            answer = value
            dialog.destroy()

        for text, value in (("Install and restart", "install"), ("Later", "later"), ("Skip this version", "skip")):
            ttk.Button(actions, text=text, style="Primary.TButton" if value == "install" else "TButton",
                       command=lambda v=value: choose(v)).pack(side="left", padx=self.px(3))
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        make_modal(dialog)
        dialog.wait_window()
        return answer

    # ── viewers on the server ──
    def _presence_key(self):
        return host_id(), self.settings.user(), self.settings["host_keys"].get(host_id(), "")

    def _refresh_viewers(self) -> None:
        key = self._presence_key()
        if self.checking_viewers or self.closing:
            return
        if not SERVER.host or not key[1] or not key[2] or key == self.refused_viewer_key:
            self.viewers = None
            return
        active = next((self.sessions[d] for d in self.sessions if self.status[d].state == OPEN), None)
        if not active and any(s.state in (CONNECTING, WAITING) or s.code in ("auth", "key_changed")
                              for s in self.status.values()):
            self.viewers = None
            return
        # Do not open a new RustDesk session just to poll. An existing tunnel already
        # knows the right SSH endpoint, including a manual RustDesk forward.
        if not active and SERVER.rustdesk_id and self.route.use_rustdesk:
            self.viewers = None
            return
        endpoint = active.endpoint if active else (SERVER.host, SERVER.ssh_port)
        plink = active.plink if active else find_tool(PLINK, self.settings)
        if not plink:
            self.viewers = None
            return
        self.checking_viewers = True
        args = key, plink, endpoint, self.settings.login()
        self.viewer_thread = threading.Thread(target=self._read_viewers, args=args, name="viewers", daemon=True)
        self.viewer_thread.start()

    def _read_viewers(self, key, plink, endpoint, login) -> None:
        result, password_file, refused, learned = None, "", False, ""
        try:
            password_file = write_password_file(plink, login[1])
            if not password_file:       # no background passwords on the command line
                return
            cmd = ssh_command(plink, *endpoint, key[2], login, password_file, "-T")
            cmd.append(presence.script({d: port_for(d) for d in DISPLAYS}))
            with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, **system.POPEN) as proc:
                self.job.add(proc)
                deadline = time.monotonic() + 15
                while not self.closing and time.monotonic() < deadline:
                    try:
                        output, errors = proc.communicate(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                else:
                    proc.kill()
                    return
                if proc.returncode == 0:
                    output = output.decode("utf-8", "replace")
                    result = presence.parse(output, DISPLAYS)
                    learned = tailnet.advertised(output)
                else:
                    # Pause polling after a rejected login to avoid repeated attempts.
                    failure = PlinkOutput(0)
                    failure.feed(errors.decode("utf-8", "replace"))
                    refused = failure.verdict().code in ("auth", "key_changed")
        except (OSError, ValueError):
            pass
        finally:
            forget_password_file(password_file)
            self._post(None, "viewers", (key, result, refused, learned))

    def _viewers_ready(self, key, result, refused, learned="") -> None:
        self.checking_viewers = False
        if key != self._presence_key():
            self._refresh_viewers()
            return
        if (result is not None and not refused and key[2] and not SERVER.tailscale_host and
                tailnet.is_ip(learned) and self.route.remembered() != learned):
            self._save("tailnet", {**self.settings["tailnet"], key[0]: [key[2], learned]})
            self.route._tail_until = 0.0
            self.log("Verified the server's Tailscale address. New tunnels will try it first.")
        if refused:
            self.refused_viewer_key = key
            self.log("User checks paused after SSH refused access. Open a tunnel to resume.")
        elif result is None and not self.viewers_failed:
            self.log("Cannot read connected users over SSH. Check server access to /proc/net/tcp.")
        self.viewers_failed = result is None
        self.viewers = result
        self.render()

    # ── status shown ──
    def is_active(self, disp: int) -> bool:
        return self.status[disp].state in (CONNECTING, OPEN, WAITING)

    def describe(self, disp: int) -> tuple[str, str, str, bool, bool]:
        """(color, text, button label, button enabled, is an error)"""
        st = self.status[disp]
        now = time.monotonic()
        opened = self._screen(disp)
        screen = "" if not opened else " Screen open, compressed." if opened.compressed else " Screen open."
        if st.state == CONNECTING:
            then = ", then I open the screen" if disp in self.open_next else ""
            return "busy", f"{st.detail or 'Connecting to the server'}{then}…", "Close tunnel", True, False
        if st.state == OPEN:
            if st.detail:
                return "busy", st.detail, "Close tunnel", True, False
            session = self.sessions.get(disp)
            name = "Tailscale" if getattr(session, "tailscale", False) is True else (
                "RustDesk" if session and SERVER.rustdesk_id and session.endpoint[0] == "127.0.0.1"
                and self.route.use_rustdesk else "Tunnel")
            return "ok", f"{name} open {duration(now - st.when)}.{screen}", "Close tunnel", True, False
        if st.state == WAITING:
            left = max(0, round(st.when - now))
            return "busy", f"{st.detail} Trying again in {left} s.", "Close tunnel", True, False
        if disp in self.foreign:
            path = system.process_path(self.foreign[disp])
            program = os.path.basename(path) or "another program"
            if program.lower() == PLINK.exe:
                return ("ok", f"Tunnel already open outside this window.{screen}",
                        "Close tunnel", True, False)
            if program.lower().removesuffix(".exe") in self.OTHER_TUNNELS:
                return "ok", f"Tunnel already open with {program}.{screen}", "Close tunnel", False, False
            return ("error", f"Port {port_for(disp)} is taken by {program}. If it is a tunnel "
                    "you opened, Open screen works all the same.", "Open tunnel", False, True)
        if st.state == FAILED:
            return "error", st.detail, "Try again", True, True
        if disp in self.start_queue:
            return "idle", "Queued.", "Open tunnel", True, False
        return "idle", "Tunnel closed.", "Open tunnel", True, False

    def render(self) -> None:
        rows = tuple(row.render() for row in self.rows.values())
        if self.rustdesk_available != bool(SERVER.rustdesk_id):
            self.rustdesk_available = bool(SERVER.rustdesk_id)
            if self.rustdesk_available:
                self.rustdesk_option.grid()
            else:
                self.rustdesk_option.grid_remove()
        self._video_summary()
        count = sum(self.status[d].state == OPEN for d in DISPLAYS)
        _paint(self.tunnel_count, text=f"{count} of {len(DISPLAYS)} tunnels open",
               foreground=COLORS["ok" if count else "muted"])
        rustdesk = self.route.rustdesk
        through = bool(rustdesk.proc or rustdesk.signing)
        user = self.settings.user() or "Choose…"
        _paint(self.user_button, text=user)
        paths = {getattr(self.sessions.get(d), "tailscale", False) is True
                 for d in DISPLAYS if self.status[d].state == OPEN}
        path = (", through Tailscale" if paths == {True} else ", through RustDesk" if through and True not in paths
                else ", multiple routes" if len(paths) > 1 else "")
        address = (f"on {SERVER.host}, port {SERVER.ssh_port}" + path
                   if SERVER.host else "Choose a connection file in Required programs.")
        _paint(self.address, text=address)
        if through:
            hide = rustdesk.can_hide() and not self.route.signing_in
            _paint(self.rustdesk_button, text="Hide RustDesk" if hide else "Show RustDesk")
        if through != self.rustdesk_visible:
            self.rustdesk_visible = through
            if through:
                self.rustdesk_button.grid()
            else:
                self.rustdesk_button.grid_remove()
        active = any(self.is_active(d) for d in DISPLAYS)
        startable = any(not self.is_active(d) and d not in self.foreign for d in DISPLAYS)
        _paint(self.start_all_button, state="normal" if startable else "disabled")
        _paint(self.stop_all_button, state="normal" if active or self.start_queue else "disabled")
        shown = rows, user, address, through
        if self.shown is None:
            self._fit()
        elif shown != self.shown:
            if self.shown[1:] != shown[1:]:
                self._later("wrap", 95, self._wrap_columns)
            self._measure_after_layout()
        self.shown = shown

    # ── tunnels ──
    def toggle_tunnel(self, disp: int) -> None:
        if self.is_active(disp):
            self.close_tunnel(disp)
            return
        self.scan_ports()
        if disp in self.foreign:
            self._close_foreign(disp)
        else:
            self.open_tunnel(disp)

    def open_tunnel(self, disp: int) -> None:
        if self.is_active(disp):
            return
        plink = find_tool(PLINK, self.settings)
        ready = plink and SERVER.host
        if not ready or not (self.settings.user() or self.ask_user()):
            self.open_next.pop(disp, None)
            self.start_queue.clear()
            if not ready:
                self.open_setup()
            self.render()
            return
        if disp in self.start_queue:
            self.start_queue.remove(disp)
        self.foreign.pop(disp, None)
        self.status[disp] = Status(CONNECTING)
        self.sessions[disp] = Session(
            disp, plink,
            host_key=lambda: self.settings["host_keys"].get(host_id(), ""),
            auto_reconnect=lambda: self.settings["auto_reconnect"],
            post=self._post, job=self.job, previous=self.sessions.get(disp), route=self.route,
            login=self.settings.login)
        self.sessions[disp].start()
        self.render()

    def close_tunnel(self, disp: int) -> None:
        self.open_next.pop(disp, None)
        if disp in self.start_queue:
            self.start_queue.remove(disp)
        for waiting in (self.login_waiting, self.password_waiting):
            if disp in waiting:
                waiting.remove(disp)
        if disp in self.sessions:
            self.sessions[disp].stop()
        self._drop_screen(disp)
        self.status[disp] = Status(CLOSED)
        self._start_next()
        self.render()

    def restart_tunnel(self, disp: int) -> None:
        again, before = disp in self.open_next, self.open_next.get(disp)
        dropped = self._drop_screen(disp)
        self.close_tunnel(disp)
        if again or dropped:
            self.open_next[disp] = dropped or before
        self.open_tunnel(disp)

    def start_all(self) -> None:
        # One at a time: if the password or the key is wrong it stops at the first one, instead of
        # being refused five times in a row by the server.
        self.scan_ports()
        self.start_queue = [d for d in DISPLAYS if not self.is_active(d) and d not in self.foreign]
        self._start_next()
        self.render()

    def stop_all(self) -> None:
        self.start_queue.clear()
        for disp in DISPLAYS:
            if self.is_active(disp):
                self.close_tunnel(disp)
        self.render()

    def _start_next(self) -> None:
        if self.start_queue and not any(s.state == CONNECTING for s in self.status.values()):
            self.open_tunnel(self.start_queue[0])

    def _close_foreign(self, disp: int) -> None:
        pid = self.foreign[disp]
        if os.path.basename(system.process_path(pid)).lower() != PLINK.exe:
            self.render()
            return
        if messagebox.askokcancel(
                APP_NAME,
                f"Tunnel :{disp} was opened by another plink (process {pid}), not by this window."
                "\n\nClose it? Whoever is using it will be disconnected.",
                icon="warning", default="cancel", parent=self.master):
            # The question may stay open for long: check again who is on the port.
            if system.listening_ports([port_for(disp)]).get(port_for(disp)) == pid and not system.terminate_pid(pid):
                messagebox.showerror(APP_NAME, "The system does not let me close that process.",
                                     parent=self.master)
            self.timers["rescan"] = self.master.after(300, self._rescan)

    def _poll_ports(self) -> None:
        # Linux may need to enumerate /proc/*/fd. Never do the periodic scan
        # on Tk's event thread or let a stale scan overwrite a button action.
        if self.port_scan and self.port_scan.is_alive():
            return
        generation = self.port_generation
        ports = [port_for(disp) for disp in DISPLAYS]

        def worker():
            try:
                result = system.listening_ports(ports)
            except OSError:
                result = None
            self._post(None, "ports", (generation, result))

        self.port_scan = threading.Thread(target=worker, daemon=True, name="listening-ports")
        self.port_scan.start()

    def _rescan(self) -> None:
        self.scan_ports()
        self._after_port_scan()

    def _after_port_scan(self) -> None:
        if not self.login_waiting and not self.key_waiting and self.events.empty() \
                and not any(s.alive() for s in self.sessions.values()):
            self.route.close_if_idle()
        self.render()

    def scan_ports(self) -> None:
        """Look for whoever holds the ports of the displays that were not opened from here."""
        self.port_generation += 1
        self._apply_ports(system.listening_ports([port_for(disp) for disp in DISPLAYS]))

    def _apply_ports(self, busy) -> None:
        self.foreign = {}
        for disp in DISPLAYS:
            pid = busy.get(port_for(disp))
            session = self.sessions.get(disp)
            if pid is not None and not self.is_active(disp) and not (session and session.alive()):
                self.foreign[disp] = pid

    # ── screens ──
    def _screen(self, disp: int) -> Screen | None:
        """The open window of a display, if there is one."""
        screen = self.screens.get(disp)
        return screen if screen and screen.proc.poll() is None else None

    def _drop_screen(self, disp: int) -> Screen | None:
        """Close the screen of a display and return it, with the place it had.

        When the tunnel is gone it is of no use: it does not reconnect, and TightVNC would leave an error
        to dismiss by hand.
        """
        screen = self._screen(disp)
        self.screens.pop(disp, None)
        if screen:
            screen.place = screen.place or system.window_place(screen.proc.pid)
            screen.proc.kill()
            if not self.closing:
                self._later("check_viewers", 1000, self._refresh_viewers)
        return screen

    def _can_open(self, disp: int) -> bool:
        """Is there what it takes to open this display, with or without compression?"""
        libraries = "" if not media.FROZEN or not video_libraries_missing() else (
            f" two Python libraries. Install them with:\n\n{system.PIP} install av pygame-ce\n\n"
            "The program in a single file already has them inside.")
        if libraries and builtin_viewer(self.settings, False):
            messagebox.showerror(APP_NAME, "Showing the displays needs" + libraries, parent=self.master)
            return False
        if self.settings["independent_pointers"] and disp in self.foreign:
            self._need_own_tunnel()
            return False
        if self.compressed(disp):
            problem = ""
            if libraries:
                problem = "Compression needs" + libraries
            elif disp in self.foreign:
                problem = (f"Tunnel :{disp} was opened by another program. Compression also needs the SSH "
                           "connection: to use it, close that tunnel first.")
            if not problem:
                return True
            if not messagebox.askyesno(APP_NAME, problem + "\n\nOpen the display without compression?",
                                       parent=self.master):
                return False
            self.set_mode("raw", disp)
        return True

    def open_screen(self, disp: int) -> None:
        screen = self._screen(disp)
        if screen and (system.focus_window_of(screen.proc.pid) or time.monotonic() - screen.started < self.START_TIME):
            return
        self._drop_screen(disp)
        self.scan_ports()
        if not self._can_open(disp):
            return
        if self.status[disp].state == OPEN or disp in self.foreign:
            self._start_screen(disp)
            return
        before = self.open_next.get(disp)
        if self.status[disp].state == WAITING:      # do not wait for the next attempt
            self.close_tunnel(disp)
        self.open_next[disp] = before
        self.open_tunnel(disp)
        self.render()

    def _start_screen(self, disp: int, before: Screen | None = None) -> None:
        """Open the window of a display, in the place of the one it had before."""
        settings, compressed = self.settings, self.compressed(disp)
        profile = PROFILES.get(settings["profile"], PROFILES["slow"])
        try:
            media_id = os.urandom(8).hex()
            viewer = "" if builtin_viewer(settings, compressed) else find_tool(VIEWER, settings)
            internal = not viewer
            if internal:
                options = {
                    "disp": disp, "vnc_port": port_for(disp), "name": settings["names"].get(str(disp), ""),
                    "compressed": compressed, "profile": settings["profile"],
                    "media_id": media_id, "transport": self.video_mode(disp),
                    "show_remote_cursor": settings["show_remote_cursor"],
                    "independent_pointers": settings["independent_pointers"],
                    "user": settings.login()[0], "users": settings.users(), "settings": str(settings.path),
                    "fullscreen": settings["fullscreen"], "view_only": settings["view_only"], "fit": settings["fit"]}
                if compressed or settings["independent_pointers"]:
                    if disp not in self.sessions:
                        self._need_own_tunnel()
                        return
                    host, port = self.sessions[disp].endpoint
                    options["tailscale"] = getattr(self.sessions[disp], "tailscale", False) is True
                    if options["tailscale"]:
                        options["service_ip"] = self.sessions[disp].service_ip
                    options["rustdesk"] = bool(not options["tailscale"] and SERVER.rustdesk_id and host == "127.0.0.1" and
                                               (settings["use_rustdesk"] or port == RUSTDESK_MANUAL_PORT
                                                or (host, port) != (SERVER.host, SERVER.ssh_port)))
                    options.update(plink=self.sessions[disp].plink, host=host, port=port,
                                   host_key=settings["host_keys"].get(host_id(), ""))
                proc = subprocess.Popen(video_command(options), **system.POPEN, **system.own_copy())
                self.job.add(proc)
            else:
                proc = subprocess.Popen(viewer_command(viewer, disp, profile, settings["view_only"],
                                                       settings["fullscreen"], settings["fit"]))
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"The screen of :{disp} could not be opened:\n{exc}",
                                 parent=self.master)
            return
        place = before.place if before else None
        if place:
            kind = system.VIDEO_WINDOW_CLASS if internal else "tvnviewer-session-window"
            place = kind, place[1]
        self.screens[disp] = Screen(compressed, proc, time.monotonic(), place, internal=internal, media_id=media_id)
        self._later("check_viewers", 3000, self._refresh_viewers)
        self.log(f":{disp} opening the screen" + (", compressed" if compressed else ""))
        self.render()

    def _check_screens(self) -> None:
        """Refresh viewers after a close and handle a switch to uncompressed viewing."""
        for disp, screen in list(self.screens.items()):
            code = screen.proc.poll()
            if code is None:
                continue
            del self.screens[disp]
            self._later("check_viewers", 1000, self._refresh_viewers)
            if screen.compressed and code == WITHOUT_COMPRESSION:
                self.set_mode("raw", disp)
                self.open_screen(disp)

    def _place_screens(self) -> None:
        """Put the windows of screens opened again back where they were."""
        now = time.monotonic()
        for screen in (s for s in self.screens.values() if s.place):
            if system.set_window_place(screen.proc.pid, *screen.place):
                screen.placed = screen.placed or now
            # TightVNC resizes its window by itself just after opening it: keep at it for a second.
            if now - screen.started > 20 or screen.placed and now - screen.placed > 1:
                screen.place = None

    # ── events from the tunnels ──
    def _post(self, session: "Session | None", kind: str, value) -> None:
        self.events.put((session, kind, value))     # called from the threads

    def _pump(self) -> None:
        self._place_screens()
        self._check_screens()
        changed = False
        try:
            while True:
                session, kind, value = self.events.get_nowait()
                if kind == "ports":
                    generation, busy = value
                    if generation == self.port_generation:
                        if busy is not None:
                            self._apply_ports(busy)
                        self._after_port_scan()
                elif kind == "viewers":
                    self._viewers_ready(*value)
                elif kind == "login":
                    self.master.after_idle(self._sign_in_ended, *value)
                elif kind == "log":
                    self.log(f":{session.disp} {value}")
                elif self.sessions.get(session.disp) is session and not session.stopped():
                    self._on_status(session.disp, value)
                    changed = True
        except queue.Empty:
            pass
        if changed:
            self.render()

    def _on_status(self, disp: int, st: "Status") -> None:
        if st.state == OPEN and self.status[disp].state != OPEN:
            self.refused_viewer_key = None
            self._later("check_viewers", 1500, self._refresh_viewers)
        self.status[disp] = st
        if st.state in (WAITING, FAILED):
            dropped = self._drop_screen(disp)
            if dropped and st.state == WAITING:     # the screen comes back together with the tunnel
                self.open_next[disp] = dropped
        if st.state == OPEN and not st.detail:
            if disp in self.open_next:
                self._start_screen(disp, self.open_next.pop(disp))
            self._start_next()
        elif st.state == FAILED:
            if st.code in ("key_unknown", "key_changed"):
                self.key_waiting.append(disp)
                self.master.after_idle(self._ask_host_key, st)
                return
            if st.code == "auth":
                self.password_waiting.append(disp)
                self.master.after_idle(self._ask_password)
                return
            if st.code == "rd_login":
                self.login_waiting.append(disp)     # the queue goes on after the sign-in
                self.master.after_idle(self._ask_rustdesk_login)
                return
            self.open_next.pop(disp, None)
            if st.code == "port":
                self._start_next()                  # a problem of this port only
            else:
                self.start_queue.clear()            # the others would fail in the same way

    def _ask_host_key(self, st: "Status") -> None:
        if self.key_dialog_open:
            return
        self.key_dialog_open = True
        try:
            if st.code == "key_unknown":
                accepted = messagebox.askyesno(
                    APP_NAME,
                    f"This is the first time this PC connects to {SERVER.host}.\n\n"
                    f"The server shows this fingerprint:\n\n{st.fingerprint}\n\n"
                    "If you can, compare it with the one seen by a colleague who is already connected, "
                    "or with the one printed on the server by\n"
                    "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub\n\n"
                    "Is it your server? If you say yes I remember it and connect.",
                    icon="question", default="no", parent=self.master)
            else:
                known = self.settings["host_keys"].get(host_id(), "")
                accepted = messagebox.askyesno(
                    APP_NAME,
                    "WARNING: the server is not the same as before.\n\n"
                    f"Known fingerprint:\n{known or '(the one saved by PuTTY)'}\n\n"
                    f"Fingerprint now:\n{st.fingerprint}\n\n"
                    "This happens if the server was reinstalled, but also if someone is in the middle "
                    "trying to steal the password. I have not sent it yet.\n\n"
                    "Accept the new fingerprint only if you know the server has changed. Accept it?",
                    icon="warning", default="no", parent=self.master)
        finally:
            self.key_dialog_open = False
        waiting, self.key_waiting = self.key_waiting, []
        if accepted:
            self.settings["host_keys"] = {**self.settings["host_keys"], host_id(): st.fingerprint}
            for disp in waiting:
                self.open_tunnel(disp)
        else:
            self.start_queue.clear()
            for disp in waiting:
                self.open_next.pop(disp, None)
        self.render()

    # ── RustDesk ──
    def toggle_rustdesk(self) -> None:
        rustdesk = self.route.rustdesk
        if self.route.signing_in:
            shown = rustdesk.show(RustDesk.MAIN_WINDOW)
        elif rustdesk.can_hide():
            # Closing that window would end RustDesk and every tunnel in it: hiding it is safe.
            rustdesk.hide()
            shown = True
        else:
            shown = rustdesk.show()
        if not shown:
            self.master.bell()
        self.render()

    def _ask_rustdesk_login(self) -> None:
        if self.login_open or not self.login_waiting:
            return
        self.login_open = True
        before = self.route.rustdesk.token()
        why = ("This PC is already signed in to RustDesk, but its public server asks for the sign-in again: "
               "it may have expired." if before else
               "RustDesk's public servers only let you connect after a free sign-in with a Google, "
               "GitHub or Microsoft account. You do it only once on this PC.")
        if messagebox.askokcancel(
                APP_NAME,
                f"{why}\n\n"
                "I open RustDesk, which speaks the language of this PC:\n"
                "1. Click the blue Login button in the middle of its window. If there is none: "
                "menu \u2261, Settings, Account, then Login (if it says Logout, click that first).\n"
                "2. Click Continue with Google, GitHub or Microsoft.\n"
                "3. Finish in the browser within 3 minutes. If RustDesk shows \"timeout\", repeat step 2.\n\n"
                "Leave the RustDesk window open: I close it and reconnect by myself as soon as you are done.",
                parent=self.master):
            self.login_thread = threading.Thread(target=self._sign_in, args=(before,), daemon=True)
            self.login_thread.start()
        else:
            self._sign_in_ended(False)

    def _sign_in(self, before: str) -> None:        # in a thread of its own
        try:
            result = self.route.sign_in(before, lambda: self.closing), "", True
        except RouteError as exc:
            result = False, str(exc), False
        self._post(None, "login", result)

    def _sign_in_ended(self, done: bool, error: str = "", tried: bool = False) -> None:
        self.login_open = False
        waiting, self.login_waiting = self.login_waiting, []
        if done:
            self.log("signed in to RustDesk")
        else:
            self.start_queue.clear()
        for disp in waiting:
            if done:
                self.open_tunnel(disp)
            elif not self.is_active(disp):
                self.open_next.pop(disp, None)
                if tried:
                    self.status[disp] = Status(FAILED, "RustDesk was closed before the sign-in was finished. Try "
                                               "again, and leave its window open until it closes by itself.",
                                               code="rd_login")
        self._start_next()
        self.render()
        if error:
            messagebox.showerror(APP_NAME, error, parent=self.master)

    # ── log ──
    def log(self, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {text}"
        for secret in (SERVER.rustdesk_password, SERVER.password, self.settings.login()[1]):
            if secret:
                line = line.replace(secret, "********")
        self.log_lines.append(line)
        at_end = self.log_text.yview()[1] >= 0.999
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        extra = int(self.log_text.index("end-1c").split(".")[0]) - self.log_lines.maxlen
        if extra > 0:
            self.log_text.delete("1.0", f"{extra + 1}.0")
        self.log_text.configure(state="disabled")
        if at_end:
            self.log_text.see("end")

    def toggle_log(self) -> None:
        master = self.master
        self.log_open = not self.log_open
        if self.log_open:
            self.height_without_log = master.winfo_height()
            self.log_frame.grid(row=5, column=0, sticky="nsew", pady=(self.px(12), 0))
            self.log_button.configure(text="Hide log")
        else:
            self.log_frame.grid_remove()
            self.log_button.configure(text="Show log")
        self._later("window", 800, self._save_window)
        self._fit()
        if window_state(master) == "normal":        # when maximized the room is already there
            height = self.height_without_log
            if self.log_open:
                height = min(max(height, master.winfo_reqheight()), master.winfo_screenheight() - self.px(80))
            master.geometry(f"{master.winfo_width()}x{height}")
        self.log_text.see("end")

    # ── other ──
    def copy(self, text: str) -> None:
        self.master.clipboard_clear()
        self.master.clipboard_append(text)

    def rename(self, disp: int) -> None:
        names = self.settings["names"]
        name = simpledialog.askstring(APP_NAME, f"Name of display :{disp} (empty to remove it)",
                                      initialvalue=names.get(str(disp), ""), parent=self.master)
        if name is not None:
            names = {k: v for k, v in names.items() if k != str(disp)}
            if name.strip():
                names[str(disp)] = name.strip()[:30]
            self.settings["names"] = names
            self.render()

    def open_setup(self) -> None:
        if self.setup and self.setup.winfo_exists():
            self.setup.lift()
            self.setup.focus_set()
        else:
            self.setup = SetupWindow(self)

    def quit(self) -> None:
        opened = [d for d in DISPLAYS if self.status[d].state == OPEN]
        if opened and not messagebox.askokcancel(
                APP_NAME,
                ("There is an open tunnel" if len(opened) == 1 else f"There are {len(opened)} open tunnels")
                + ". Quitting closes everything and disconnects the open screens.\n\nQuit?",
                parent=self.master):
            return
        self._save_window()
        if self.installation and self.settings.problem:
            messagebox.showerror(APP_NAME, "Cannot save the settings. Update cancelled.", parent=self.master)
            return
        if self.updating:
            self.updating.cancel()
        self.closing = True
        for timer in self.timers.values():
            self.master.after_cancel(timer)
        for disp in DISPLAYS:
            if self.is_active(disp):
                self._drop_screen(disp)
        for session in self.sessions.values():
            session.stop()
        for thread in (*self.sessions.values(), self.login_thread, self.viewer_thread):
            if thread:
                thread.join(2)
        self.route.rustdesk.stop()
        self.route.network.close()
        self.master.destroy()


# ───────────────────────── Guided setup ─────────────────────────
class UserWindow(tk.Toplevel):
    """Asks which user name to use on the server: one of the known ones, or a new one."""
    ANOTHER = " "               # no user name can be this

    def __init__(self, app: "TunnelManagerApp", adding: bool = False):
        super().__init__(app.master, bg=COLORS["bg"])
        self.answer = ""
        px, settings = app.px, app.settings
        self.title(APP_NAME)
        self.resizable(False, False)
        self.transient(app.master)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Return>", lambda _e: self.accept())
        outer = ttk.Frame(self, padding=px(18))
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Which user name on the server?", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="I remember it. You can change it at the top of the window.",
                  style="Muted.TLabel").pack(anchor="w", pady=(px(2), px(10)))
        self.choice = tk.StringVar(self, self.ANOTHER if adding else settings.login()[0])
        for name in settings.users():
            ttk.Radiobutton(outer, text=name, value=name, variable=self.choice).pack(anchor="w", pady=px(2))
        line = ttk.Frame(outer)
        line.pack(anchor="w", fill="x", pady=px(2))
        ttk.Radiobutton(line, text="Another:", value=self.ANOTHER, variable=self.choice,
                        command=lambda: self.entry.focus_set()).pack(side="left")
        self.entry = ttk.Entry(line, width=24)
        self.entry.pack(side="left", padx=(px(8), 0))
        for event in ("<Key>", "<Button-1>"):
            self.entry.bind(event, lambda e: e.keysym in ("Return", "Escape", "Tab")
                            or self.choice.set(self.ANOTHER))
        self.error = ttk.Label(outer, foreground=COLORS["error"], wraplength=px(320), justify="left")
        buttons = ttk.Frame(outer)
        buttons.pack(side="bottom", anchor="e", pady=(px(14), 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left", padx=(0, px(6)))
        self.go_on = ttk.Button(buttons, text="Continue", style="Primary.TButton", command=self.accept)
        self.go_on.pack(side="left")
        self.update_idletasks()
        x = app.master.winfo_rootx() + (app.master.winfo_width() - self.winfo_reqwidth()) // 2
        self.geometry(f"+{max(x, self.winfo_vrootx())}+{app.master.winfo_rooty() + px(60)}")
        make_modal(self)
        (self.entry if adding else self.go_on).focus_set()

    def accept(self) -> None:
        name = self.choice.get()
        if name == self.ANOTHER:
            name = self.entry.get().strip()
        if USER_NAME.fullmatch(name):
            self.answer = name
            self.destroy()
            return
        self.error.configure(text="A user name has only letters, digits, dots, dashes and underscores."
                             if name else "Type the user name.")
        self.error.pack(anchor="w", pady=(4, 0))
        self.entry.focus_set()

    def wait(self) -> str:
        """The name, or an empty string if the user gives up."""
        self.wait_window()
        return self.answer


class SetupWindow(tk.Toplevel):
    """Shows what is there and what is missing, and installs the missing pieces."""

    def __init__(self, app: "TunnelManagerApp"):
        super().__init__(app.master, bg=COLORS["bg"])
        self.app = app
        self.busy = False
        self.messages: queue.Queue = queue.Queue()
        self.title("Required programs")
        self.resizable(False, False)
        self.transient(app.master)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())
        self._build()
        self.refresh()
        self.update_idletasks()
        x = app.master.winfo_rootx() + (app.master.winfo_width() - self.winfo_reqwidth()) // 2
        self.geometry(f"+{max(x, self.winfo_vrootx())}+{app.master.winfo_rooty() + app.px(40)}")
        make_modal(self)
        self.focus_set()

    def _build(self) -> None:
        px = self.app.px
        outer = ttk.Frame(self, padding=px(18))
        outer.pack(fill="both", expand=True)
        self.headline = ttk.Label(outer, style="Title.TLabel")
        self.headline.grid(row=0, column=0, sticky="w")
        self.intro = ttk.Label(outer, wraplength=px(520), justify="left")
        self.intro.grid(row=1, column=0, sticky="w", pady=(px(4), px(12)))

        def new_card(row: int, title: str, purpose: str) -> tuple[ttk.Frame, ttk.Label]:
            border = ttk.Frame(outer, style="Border.TFrame")
            border.grid(row=row, column=0, sticky="ew", pady=(0, px(8)))
            border.columnconfigure(0, weight=1)
            card = ttk.Frame(border, style="Card.TFrame", padding=px(12))
            card.grid(sticky="ew")
            card.columnconfigure(0, weight=1)
            ttk.Label(card, text=title, style="Name.TLabel").grid(row=0, column=0, sticky="w")
            ttk.Label(card, text=purpose, style="Card.TLabel").grid(row=1, column=0, sticky="w")
            state = ttk.Label(card, style="Status.TLabel", wraplength=px(330), justify="left")
            state.grid(row=2, column=0, sticky="w", pady=(px(4), 0))
            return card, state

        card, self.server_state = new_card(2, "The server's data",
                                           "Its address and passwords, in a file you were given.")
        self.server_pick = ttk.Button(card, text="Choose the file…", command=self.pick_server)
        self.server_pick.grid(row=0, column=1, rowspan=3, padx=(px(12), 0))
        self.cards = {}
        for i, tool in enumerate(TOOLS):
            card, state = new_card(3 + i, tool.title, tool.purpose)
            site = ttk.Button(card, text="Official site", command=lambda t=tool: webbrowser.open(t.site))
            site.grid(row=0, column=1, rowspan=3, padx=(px(12), px(6)))
            pick = ttk.Button(card, text="Choose the file…", command=lambda t=tool: self.pick(t))
            if tool is not RUSTDESK:
                pick.grid(row=0, column=2, rowspan=3)
            self.cards[tool.exe] = (state, pick)

        self.progress_text = ttk.Label(outer, style="Muted.TLabel", wraplength=px(520), justify="left")
        self.progress = ttk.Progressbar(outer, mode="indeterminate")
        self.progress_text.grid(row=10, column=0, sticky="w", pady=(px(4), 0))
        self.progress.grid(row=11, column=0, sticky="ew", pady=(px(4), 0))
        self.progress.grid_remove()

        buttons = ttk.Frame(outer)
        buttons.grid(row=12, column=0, sticky="e", pady=(px(14), 0))
        self.again = ttk.Button(buttons, text="Check again", command=self.refresh)
        self.again.grid(row=0, column=0, padx=(0, px(6)))
        self.main = ttk.Button(buttons, style="Primary.TButton")
        self.main.grid(row=0, column=1)

    def missing(self) -> list[Tool]:
        return missing_tools(self.app.settings)

    def refresh(self) -> None:
        missing = self.missing()
        self.progress_text.configure(text="")
        saved = self.app.settings["server"]
        self.server_state.configure(
            style="Status.TLabel" if SERVER.host else "Error.TLabel",
            text="Remembered: the file is no longer needed."
            if SERVER.host else "What was saved cannot be read any more: choose the file again."
            if saved else f"Missing. The file is usually called {CONNECTION_FILE.name}.")
        for tool in TOOLS:
            state, _ = self.cards[tool.exe]
            path = find_tool(tool, self.app.settings)
            included = f"Version {RUSTDESK_VERSION if tool is RUSTDESK else version_text(path)}, " \
                       "included in this program: nothing to install."
            if path and tool is RUSTDESK:
                version = f"Version {version_text(path)}\n{path}" if version_text(path) else included
                state.configure(style="Status.TLabel", text=version + (
                    "\nSigned in." if self.app.route.rustdesk.token() else
                    "\nNot signed in yet: I open it when the server asks for it."))
            elif path:
                state.configure(text=included if getattr(sys, "frozen", False) and APP_DIR in Path(path).parents
                                else f"Version {version_text(path) or 'unknown'}\n{path}", style="Status.TLabel")
            else:
                state.configure(text="Missing on this PC.", style="Error.TLabel")
        if not SERVER.host:
            self.headline.configure(text="Which server?")
            self.intro.configure(text="Choose the file with the server's data, just this once: I remember what is "
                                      "inside.")
            self.main.configure(text="Choose the file…", command=self.pick_server, state="normal")
        elif not missing:
            self.headline.configure(text="Everything is in place")
            self.intro.configure(text="What is needed to connect is here.")
            self.main.configure(text="Close", command=self.close, state="normal")
        else:
            names = " and ".join(t.title for t in missing)
            self.headline.configure(text="Something is missing")
            if system.winget_path():
                self.intro.configure(
                    text=f"Connecting requires {names}. I can download and install what is missing with "
                         "winget, the Windows package manager. "
                         + ("Of TightVNC I only add the viewer, not the server; Windows will ask for "
                            "an administrator's confirmation." if VIEWER in missing else ""))
                self.main.configure(text="Install what is missing", command=self.install, state="normal")
            else:
                self.intro.configure(
                    text=f"Connecting requires {names}. {system.INSTALL_BY_HAND}, then press Check again.")
                self.main.configure(text="Open the site", state="normal",
                                    command=lambda: [webbrowser.open(t.site) for t in missing])

    def pick_server(self) -> None:
        path = filedialog.askopenfilename(parent=self, title="Where is the file with the server's data?",
                                          filetypes=[("JSON", "*.json"), ("All files", "*")])
        if not path:
            return
        try:
            self.app.import_profile(path, self)
        except ValueError as exc:
            messagebox.showerror("The server's data", str(exc), parent=self)
        self.refresh()

    def pick(self, tool: Tool) -> None:
        path = filedialog.askopenfilename(parent=self, title=f"Where is {tool.exe}?",
                                          filetypes=[(tool.exe, tool.exe), *system.PROGRAM_FILES])
        if not path:
            return
        if os.path.basename(path).lower() != tool.exe:
            messagebox.showerror("Required programs", f"The file must be called {tool.exe}.", parent=self)
            return
        self.app.settings[tool.key] = os.path.normpath(path)
        self.refresh()

    def install(self) -> None:
        tools = self.missing()
        self.busy = True
        self.stop_install = threading.Event()
        self.main.configure(text="Cancel", command=self.stop_install.set)
        for button in (self.again, self.server_pick, *(pick for _, pick in self.cards.values())):
            button.configure(state="disabled")
        self.progress.grid()
        self.progress.start(12)
        threading.Thread(target=self._install_worker, args=(tools,), daemon=True).start()
        self.after(100, self._pump)

    def _install_worker(self, tools: list[Tool]) -> None:
        errors = []
        try:
            for tool in tools:
                if self.stop_install.is_set():
                    errors.append("Installation cancelled.")
                    break
                self.messages.put(("text", f"Installing {tool.title}… Check for a Windows confirmation request."))
                error = system.install_tool(tool, lambda line: self.messages.put(("log", line)), self.stop_install)
                if not find_tool(tool, self.app.settings):
                    errors.append(f"{tool.title}: {error or 'installed, but it cannot be found. Choose the file.'}")
        except Exception as exc:
            errors.append(f"Could not finish the installation ({type(exc).__name__}). Click Check again.")
        finally:
            self.messages.put(("done", errors))

    def _pump(self) -> None:
        try:
            while True:
                kind, value = self.messages.get_nowait()
                if kind == "text":
                    self.progress_text.configure(text=value)
                elif kind == "log":
                    self.app.log(f"installation: {value}")
                else:
                    self._finished(value)
                    return
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _finished(self, errors: list[str]) -> None:
        self.busy = False
        self.progress.stop()
        self.progress.grid_remove()
        for button in (self.again, self.server_pick, *(pick for _, pick in self.cards.values())):
            button.configure(state="normal")
        self.refresh()
        self.progress_text.configure(text="\n".join(errors))
        self.app.render()

    def close(self) -> None:
        if self.busy:
            self.stop_install.set()
            return
        self.grab_release()
        self.destroy()


def main() -> None:
    if sys.argv[1:2] == ["--check-install"]:
        # No GUI, network or credentials during the updater's preflight.
        try:
            import video_window
            import pointer_session
            import wolf_stream
            import udp_video
            for helper in (pointer_session.SERVER, udp_video.SERVER, APP_DIR / "wolf_x11.py"):
                compile(helper.read_bytes(), helper.name, "exec")
            if updater.FROZEN:
                import av
                import rfb_images
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                AESGCM.generate_key(256)
                av.Codec("hevc", "r")
                subprocess.run([wolf_stream.receiver(), "--check"], timeout=8, check=True, **system.POPEN)
                subprocess.run([vtm_network.executable(), "--check"], timeout=10, check=True, **system.POPEN)
                if not (TOOLS_DIR / PLINK.exe).is_file() or not (
                        TOOLS_DIR / system.RUSTDESK_ARCHIVE.format(RUSTDESK_VERSION)).is_file():
                    sys.exit(1)
        except Exception:
            sys.exit(1)
        sys.exit(0 if sys.argv[2:] == [updater.VERSION] else 1)
    if sys.argv[1:2] == ["--video"]:
        sys.exit(run_video(json.loads(sys.argv[2])))
    if not system.only_instance(APP_NAME):
        return
    system.prepare_process(video=False)
    root = tk.Tk(className=system.WINDOW_CLASS)
    app = TunnelManagerApp(root)
    root.report_callback_exception = lambda *error: app.log(
        "internal error: " + "".join(traceback.format_exception(*error)).strip())
    root.mainloop()
    if app.installation:
        try:
            app.installation.restart()
        except (OSError, updater.UpdateError) as exc:
            system.show_error(APP_NAME, f"The update could not be completed.\n{exc}")


if __name__ == "__main__":
    try:
        main()
    except Exception:           # started without a console: otherwise it would vanish silently
        system.show_error(APP_NAME, traceback.format_exc())
        raise
