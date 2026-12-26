"""VNC Tunnel Manager

Opens SSH tunnels to the server with plink (PuTTY) and shows its displays through them, either as a
video compressed by the server's graphics card (compression on) or with TightVNC Viewer (off). If
the server does not answer directly it gets there through RustDesk. At startup it checks that the
programs it needs are there, and offers to install what is missing.

It only uses Python's standard library (3.9 or later, with Tkinter). Compression also needs PyAV and
pygame-ce, which are already inside the .exe.
"""
from __future__ import annotations

import base64
import ctypes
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
import winreg
import zipfile
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

# ───────────────────────── Connection ─────────────────────────
# Same values as the original program. The passwords are in server_passwords.py, which git ignores.
try:
    from server_passwords import RUSTDESK_PASS, SSH_PASS
except ImportError:
    SSH_PASS = RUSTDESK_PASS = ""
REMOTE_HOST = "server.example.com"
SSH_PORT = 22022
SSH_USER = "anna"
SSH_USERS = (SSH_USER, "bob")       # the names suggested; others can be added in the window
TVNVIEWER = r"C:\Program Files\TightVNC\tvnviewer.exe"
DISPLAYS = [101, 102, 103, 104, 105]

# Going through RustDesk, used only when the server does not answer directly.
RUSTDESK_ID = "123456789"                 # without spaces; empty not to use RustDesk
# Where the SSH service may answer, as seen from the server itself: tried in order.
RUSTDESK_TARGETS = (("127.0.0.1", 22), ("127.0.0.1", SSH_PORT), (REMOTE_HOST, SSH_PORT))
# Local port of the tunnel to the server's SSH that the user may already have opened in RustDesk.
RUSTDESK_MANUAL_PORT = 2222


def port_for(disp: int) -> int:
    """VNC port of the display, the same on the server and on this PC."""
    return 6000 + (disp - 100)


# ───────────────────────── Settings ─────────────────────────
APP_NAME = "VNC Tunnel Manager"
APP_DIR = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)
CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "VncTunnelManager"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VncTunnelManager"
RUSTDESK_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "RustDesk"
RUSTDESK_VERSION = "1.5.5"

CONNECT_TIMEOUT = 40                      # seconds to open a tunnel
RETRY_DELAYS = (2, 5, 10, 20, 30)         # waits between one attempt and the next
CREATE_NO_WINDOW = 0x08000000
SW_HIDE, SW_SHOW, SW_RESTORE = 0, 5, 9


class Settings:
    """What the user chose, saved at every change. A program cannot write inside its own .exe, so it
    is kept in a file of the Windows account: a new version of the program finds it there too."""

    DEFAULTS = {
        "host_keys": {},        # "host:port" -> accepted fingerprint
        "plink_path": "",
        "viewer_path": "",
        "profile": "slow",
        "view_only": False,
        "fullscreen": False,
        "fit": True,            # shrinks displays larger than the monitor
        "auto_reconnect": True,
        "names": {},            # "101" -> name chosen by the user
        "compression": {},      # "101" -> False where the user turned it off
        "user": "",             # the user name on the server; empty until it is asked
        "users": [],            # names added to SSH_USERS
        "passwords": {},        # user name -> its password, if not the usual one (see `encrypt`)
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

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value
        self.save()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
            self.problem = ""
        except OSError as exc:
            self.problem = str(exc)     # the preferences still hold for this session

    def users(self) -> list[str]:
        added = [name for name in self["users"] if isinstance(name, str) and USER_NAME.fullmatch(name)]
        return list(dict.fromkeys((*SSH_USERS, *added)))

    def user(self) -> str:
        """The chosen user name. Empty if it has not been asked yet."""
        return self["user"] if self["user"] in self.users() else ""

    def password(self, user: str) -> str:
        """The usual password, unless this user has been given another."""
        try:
            return decrypt(self["passwords"][user])
        except (KeyError, TypeError, ValueError, OSError):
            return SSH_PASS

    def login(self) -> tuple[str, str]:
        user = self.user() or SSH_USER
        return user, self.password(user)


# No spaces, "@" or leading dash: the name goes on plink's command line.
USER_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


# ───────────────────────── Windows functions ─────────────────────────
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_iphlpapi = ctypes.WinDLL("iphlpapi")
_version = ctypes.WinDLL("version")
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)

_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
_kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
_kernel32.SetInformationJobObject.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
_kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
_user32.FindWindowW.restype = wintypes.HWND
_user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
_user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_user32.IsWindowVisible.argtypes = (wintypes.HWND,)
_user32.IsIconic.argtypes = (wintypes.HWND,)
_user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)     # does not wait for the other program
_user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_user32.SendMessageTimeoutW.argtypes = (
    wintypes.HWND, wintypes.UINT, ctypes.c_void_p, wintypes.LPCWSTR, wintypes.UINT, wintypes.UINT,
    ctypes.c_void_p)
_user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = (_WNDENUMPROC, wintypes.LPARAM)


class _Placement(ctypes.Structure):
    _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                ("minimized", wintypes.POINT), ("maximized", wintypes.POINT), ("normal", wintypes.RECT)]


_user32.GetWindowPlacement.argtypes = (wintypes.HWND, ctypes.POINTER(_Placement))
_user32.SetWindowPlacement.argtypes = (wintypes.HWND, ctypes.POINTER(_Placement))

class _TcpRow(ctypes.Structure):
    _fields_ = [(n, wintypes.DWORD) for n in
                ("state", "local_addr", "local_port", "remote_addr", "remote_port", "pid")]


def listening_ports() -> dict[int, int]:
    """TCP ports (IPv4) listening on this PC: port -> PID of the program."""
    size = wintypes.DWORD(0)
    AF_INET, TABLE_OWNER_PID_LISTENER, TOO_SMALL = 2, 3, 122
    _iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                  TABLE_OWNER_PID_LISTENER, 0)
    for _ in range(5):          # the table can grow between one call and the next
        buf = ctypes.create_string_buffer(size.value + 1024)
        size = wintypes.DWORD(len(buf))
        rc = _iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET,
                                           TABLE_OWNER_PID_LISTENER, 0)
        if rc == 0:
            count = wintypes.DWORD.from_buffer(buf).value
            rows = (_TcpRow * count).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
            return {socket.ntohs(r.local_port & 0xFFFF): r.pid for r in rows}
        if rc != TOO_SMALL:
            break
    return {}


def process_path(pid: int) -> str:
    """Path of the program with that PID, or an empty string if it cannot be read."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        ok = _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        return buf.value if ok else ""
    finally:
        _kernel32.CloseHandle(handle)


def terminate_pid(pid: int) -> bool:
    PROCESS_TERMINATE = 0x0001
    handle = _kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(_kernel32.TerminateProcess(handle, 1))
    finally:
        _kernel32.CloseHandle(handle)


def file_version(path: str) -> tuple[int, ...]:
    """Version written in the executable, such as (0, 85, 0, 0). Empty if missing."""
    size = _version.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return ()
    buf = ctypes.create_string_buffer(size)
    if not _version.GetFileVersionInfoW(str(path), 0, size, buf):
        return ()
    ptr, length = ctypes.c_void_p(), wintypes.UINT()
    if not _version.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
        return ()
    info = ctypes.cast(ptr, ctypes.POINTER(wintypes.DWORD * 13)).contents
    return (info[2] >> 16, info[2] & 0xFFFF, info[3] >> 16, info[3] & 0xFFFF)


class ChildJob:
    """Ties processes to this one: if this program dies, they die too.

    Without it, after a crash the tunnels would stay open and nobody could close them from the
    window any more.
    """

    def __init__(self):
        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("Basic", Basic),
                        ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        KILL_ON_JOB_CLOSE, EXTENDED_LIMIT_INFORMATION = 0x2000, 9
        # What those processes start stays out: closing the program must not close the browser
        # RustDesk opened to sign in.
        SILENT_BREAKAWAY_OK = 0x1000
        self._handle = _kernel32.CreateJobObjectW(None, None)
        if self._handle:
            info = Extended()
            info.Basic.LimitFlags = KILL_ON_JOB_CLOSE | SILENT_BREAKAWAY_OK
            _kernel32.SetInformationJobObject(self._handle, EXTENDED_LIMIT_INFORMATION,
                                              ctypes.byref(info), ctypes.sizeof(info))

    def add(self, proc: subprocess.Popen) -> None:
        if self._handle:
            _kernel32.AssignProcessToJobObject(self._handle, int(proc._handle))


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


_kernel32.LocalFree.argtypes = (ctypes.c_void_p,)


def _protect(function, data: bytes) -> bytes:
    buffer, result = ctypes.create_string_buffer(data, len(data)), _Blob()
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not function(ctypes.byref(source), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN,
                    ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        _kernel32.LocalFree(result.data)


def encrypt(text: str) -> str:
    """Windows encrypts it so that only this account, on this PC, can read it again."""
    return base64.b64encode(_protect(_crypt32.CryptProtectData, text.encode())).decode()


def decrypt(text: str) -> str:
    return _protect(_crypt32.CryptUnprotectData, base64.b64decode(text)).decode()


def windows_of(pid: int) -> list[tuple[int, str, str]]:
    """Windows of a process, hidden ones too: (window, class, title)."""
    found = []

    @_WNDENUMPROC
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            kind, title = ctypes.create_unicode_buffer(128), ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, kind, 128)
            _user32.GetWindowTextW(hwnd, title, 256)
            found.append((hwnd, kind.value, title.value))
        return True

    _user32.EnumWindows(visit, 0)
    return found


def set_window_title(hwnd, title: str) -> None:
    WM_SETTEXT, SMTO_ABORTIFHUNG = 0x000C, 0x0002
    _user32.SendMessageTimeoutW(hwnd, WM_SETTEXT, None, title, SMTO_ABORTIFHUNG, 200, None)


def focus_window_of(pid: int) -> bool:
    """Bring the window of a process to the front. False if it does not have one yet."""
    for hwnd, _, _ in windows_of(pid):
        if _user32.IsWindowVisible(hwnd):
            focus_window(hwnd)
            return True
    return False


def focus_window(hwnd) -> None:
    if _user32.IsIconic(hwnd):
        _user32.ShowWindowAsync(hwnd, SW_RESTORE)
    _user32.SetForegroundWindow(hwnd)


def window_place(pid: int) -> tuple | None:
    """Class, position and size of the window of a process, to give them to another one later."""
    for hwnd, kind, _ in windows_of(pid):
        place = _Placement(ctypes.sizeof(_Placement))
        if _user32.IsWindowVisible(hwnd) and _user32.GetWindowPlacement(hwnd, ctypes.byref(place)):
            return kind, place
    return None


def set_window_place(pid: int, kind: str, place: _Placement) -> bool:
    """Move the window of a process there. False if it does not have that window yet."""
    for hwnd, found, _ in windows_of(pid):
        if found == kind and _user32.IsWindowVisible(hwnd):
            return bool(_user32.SetWindowPlacement(hwnd, ctypes.byref(place)))
    return False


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
    key="plink_path", exe="plink.exe", title="PuTTY (plink)",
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
    key="", exe="rustdesk.exe", title="RustDesk",
    purpose="Reaches the server when it does not answer directly.",
    folder="RustDesk", default="",
    winget=("--id", "RustDesk.RustDesk"),
    site="https://rustdesk.com/")

TOOLS = (PLINK, VIEWER, RUSTDESK)


def missing_tools(settings: Settings) -> list[Tool]:
    return [tool for tool in TOOLS if (tool is not RUSTDESK or RUSTDESK_ID) and not find_tool(tool, settings)]


def _registry_value(root, key: str, name: str) -> str:
    try:
        with winreg.OpenKey(root, key) as handle:
            value, _ = winreg.QueryValueEx(handle, name)
            return os.path.expandvars(value) if isinstance(value, str) else ""
    except OSError:
        return ""


def _search_folders() -> list[str]:
    """Folders in PATH, read again from the registry.

    The PATH received at startup does not change when a program is installed: without reading it
    again, everything would have to be closed and opened after each installation.
    """
    machine = _registry_value(
        winreg.HKEY_LOCAL_MACHINE,
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", "Path")
    user = _registry_value(winreg.HKEY_CURRENT_USER, "Environment", "Path")
    links = os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\WinGet\Links")
    folders = f"{os.environ.get('PATH', '')};{machine};{user};{links}".split(";")
    return [f.strip().strip('"') for f in folders if os.path.isabs(f.strip().strip('"'))]


def find_tool(tool: Tool, settings: Settings) -> str:
    """Absolute path of the program, or an empty string if it cannot be found."""
    if tool is RUSTDESK:
        return rustdesk_source()
    chosen = settings[tool.key]
    if chosen and os.path.isfile(chosen):
        return chosen
    if tool.default and os.path.isfile(tool.default):
        return tool.default

    candidates = [str(APP_DIR / "tools" / tool.exe)]
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        candidates.append(_registry_value(
            root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{tool.exe}", ""))
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if os.environ.get(var):
            candidates.append(os.path.join(os.environ[var], tool.folder, tool.exe))
    candidates += [os.path.join(folder, tool.exe) for folder in _search_folders()]
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages"
    candidates += map(str, packages.glob(f"{tool.winget[1]}_*/**/{tool.exe}"))

    found = [c.strip('"') for c in dict.fromkeys(candidates) if c and os.path.isfile(c.strip('"'))]
    # Among several copies the newest wins: old versions of plink cannot talk to up-to-date
    # servers.
    return max(found, key=file_version, default="")


def version_text(path: str) -> str:
    version = file_version(path)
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
    return f"{REMOTE_HOST}:{SSH_PORT}"


PUTTY_SESSIONS = r"Software\SimonTatham\PuTTY\Sessions"
PUTTY_SESSION = "VncTunnelManager"
KEEPALIVE_SECONDS = 30


def prepare_putty_session() -> bool:
    """Create the PuTTY session that makes plink check the line regularly.

    Without those messages plink does not notice a dead line (Wi-Fi gone, PC back from sleep) and
    the tunnel looks open forever. They cannot be asked for on the command line: they only exist as
    a session setting. It starts from the user's default settings, which plink would use anyway.
    """
    values = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{PUTTY_SESSIONS}\Default%20Settings") as key:
            for i in range(winreg.QueryInfoKey(key)[1]):
                name, value, kind = winreg.EnumValue(key, i)
                values[name] = (kind, value)
    except OSError:
        pass
    values.pop("HostName", None)        # the server is given on the command line
    values["PingInterval"] = (winreg.REG_DWORD, 0)
    values["PingIntervalSecs"] = (winreg.REG_DWORD, KEEPALIVE_SECONDS)
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{PUTTY_SESSIONS}\{PUTTY_SESSION}") as key:
            for name, (kind, value) in values.items():
                winreg.SetValueEx(key, name, 0, kind, value)
    except OSError:
        return False
    return True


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
    (r"Host does not exist|Host not found|getaddrinfo|gethostbyname",
     Failure("dns", f"{REMOTE_HOST} cannot be found. Check your Internet connection.", True)),
    (r"Connection refused",
     Failure("refused", f"The server refuses port {SSH_PORT}: its SSH service may be off.", True)),
    (r"timed out",
     Failure("timeout", "The server does not answer: it may be off or unreachable.", True)),
    (r"unreachable|Network is down|No route to host|Host is down|Cannot assign requested address",
     Failure("network", "This PC cannot reach the network.", True)),
    (r"connection abort|dropped connection on reset",
     Failure("dropped", "The connection dropped: this PC's network or the server stopped answering.",
             True)),
    (r"unexpectedly closed|reset by peer|Remote side|Disconnected",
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
    installed = os.path.join(os.environ.get("ProgramFiles", ""), "RustDesk", "rustdesk.exe")
    name = f"rustdesk-{RUSTDESK_VERSION}"
    places = (str(APP_DIR / "tools" / f"{name}.zip"), str(DATA_DIR / name / "rustdesk.exe"), installed)
    return next(filter(os.path.isfile, places), "")


def rustdesk_program() -> str:
    """rustdesk.exe ready to run, unpacked the first time. Empty if it is missing."""
    folder = DATA_DIR / f"rustdesk-{RUSTDESK_VERSION}"
    archive = APP_DIR / "tools" / f"rustdesk-{RUSTDESK_VERSION}.zip"

    def complete() -> bool:
        """The antivirus may have removed a single file: then everything is unpacked again."""
        if not archive.is_file():
            return (folder / "rustdesk.exe").is_file()
        with zipfile.ZipFile(archive) as files:
            return all(entry.is_dir() or (path := folder / entry.filename).is_file()
                       and path.stat().st_size == entry.file_size for entry in files.infolist())

    if not complete() and archive.is_file():
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        for old in DATA_DIR.glob("rustdesk-*"):     # other versions, or an unpacking cut short
            shutil.rmtree(old, ignore_errors=True)
        fresh = tempfile.mkdtemp(prefix="rustdesk-", dir=DATA_DIR)
        try:
            with zipfile.ZipFile(archive) as files:
                files.extractall(fresh)
            for _ in range(20):             # the antivirus may hold files that were just written
                try:
                    os.rename(fresh, folder)
                    break
                except PermissionError:
                    time.sleep(0.25)
        finally:
            shutil.rmtree(fresh, ignore_errors=True)
    if complete():
        return str(folder / "rustdesk.exe")
    installed = os.path.join(os.environ.get("ProgramFiles", ""), "RustDesk", "rustdesk.exe")
    return installed if os.path.isfile(installed) else ""


class RustDesk:
    """The official RustDesk program, used only for its "TCP tunneling".

    It has no command line version: tunnels are written in its file about the computer to connect
    to, then `--port-forward` opens them. Started this way it does not let anyone control this PC.
    Without arguments it would, so that never happens here.
    """
    MAIN_WINDOW, TUNNEL_WINDOW = "FLUTTER_RUNNER_WIN32_WINDOW", "RustdeskMultiWindow"
    LOGIN_PAGE = "3"                    # the address book: until you sign in it is just a Login button
    PORTS = range(46001, 46100)         # our own local ports, easy to recognise in the saved file
    START_TIMEOUT = 40

    def __init__(self, job: "ChildJob"):
        self.job = job
        self.proc: subprocess.Popen | None = None
        self.ports: list[int] = []      # one local port for each entry of RUSTDESK_TARGETS
        self.shown = ""                 # the window the user must be able to see, if any
        self.log_mark: dict[Path, int] = {}
        self._put_back()                # in case the program was killed last time

    # ── RustDesk's files ──
    @staticmethod
    def _config(name: str) -> str:
        try:
            return (RUSTDESK_DIR / "config" / name).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return ""

    def peer(self) -> str:
        """The ID to call. If this PC uses a private RustDesk server, ask for the public one."""
        private = re.search(r"""(?m)^custom-rendezvous-server\s*=\s*["'][^"']""",
                            self._config("RustDesk2.toml"))
        return f"{RUSTDESK_ID}@public" if private else RUSTDESK_ID

    def _peer_file(self) -> Path:
        name = self.peer()
        if re.search(r'[<>:/\\|?*]', name):
            name = "base64_" + base64.b64encode(name.encode()).decode()
        return RUSTDESK_DIR / "config" / "peers" / f"{name}.toml"

    def _save_forwards(self, name: str, change) -> None:
        path = RUSTDESK_DIR / "config" / "peers" / name
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = path.with_suffix(".vtm")
        fresh.write_text(write_forwards(text, change(read_forwards(text)[0])), encoding="utf-8")
        os.replace(fresh, path)

    @staticmethod
    def _aside_file() -> Path:
        return RUSTDESK_DIR / "vnc-tunnel-manager.json"

    def _prepare(self) -> None:
        busy = listening_ports()
        free = (p for p in self.PORTS if p not in busy)
        self.ports = [next(free) for _ in RUSTDESK_TARGETS]
        ours = [(port, *target) for port, target in zip(self.ports, RUSTDESK_TARGETS)]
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
        busy, open_now = listening_ports(), {}
        for port, *target in read_forwards(self._config(f"peers/{self._peer_file().name}"))[0]:
            if port in self.PORTS and port in busy \
                    and os.path.basename(process_path(busy[port])).lower() == "rustdesk.exe":
                open_now[tuple(target)] = port
        if not all(target in open_now for target in RUSTDESK_TARGETS):
            return False
        self.ports = [open_now[target] for target in RUSTDESK_TARGETS]
        return True

    def token(self) -> str:
        """Mark of the RustDesk sign-in, only to see whether it changes: it never leaves here."""
        found = re.search(r"""(?m)^access_token\s*=\s*["']([^"']+)""", self._config("RustDesk_local.toml"))
        return hashlib.sha256(found.group(1).encode()).hexdigest() if found else ""

    def open_on(self, page: str) -> str | None:
        """Choose the page RustDesk's main window opens on. Returns the one there was, None if
        the file was left alone: the sign-in is in there too, so it is never rewritten blindly."""
        path = RUSTDESK_DIR / "config" / "RustDesk_local.toml"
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
    def _logs() -> dict[Path, bytes]:
        """RustDesk's current logs: ours is in flutter_ffi, one opened by the user writes in log."""
        logs = {}
        for path in (RUSTDESK_DIR / "log").glob("**/*_rCURRENT.log"):
            if path.parent.name in ("log", "flutter_ffi"):
                try:
                    logs[path] = path.read_bytes()
                except OSError:
                    pass
        return logs

    def mark_log(self) -> None:
        self.log_mark = {path: len(data) for path, data in self._logs().items()}

    def new_log(self) -> str:
        """What RustDesk has written since `mark_log`."""
        new = []
        for path, data in self._logs().items():
            size = self.log_mark.get(path, 0)
            new.append(data[size if size <= len(data) else 0:].decode("utf-8", "replace"))
        return "\n".join(new)

    # ── process ──
    def owner(self) -> int:
        """PID of whoever holds our ports: our RustDesk or the user's."""
        return listening_ports().get(self.ports[0], 0) if self.ports else 0

    def running(self) -> bool:
        return bool(self.owner())

    def ours(self) -> bool:
        """Is it the one we started? If the user had one open, that one does the work instead."""
        return bool(self.proc and self.proc.poll() is None)

    def start(self, stopped) -> None:
        self.stop()
        try:
            program = rustdesk_program()
        except (OSError, zipfile.BadZipFile) as exc:
            raise RouteError("rd_start", f"RustDesk could not be prepared: {exc}", True) from exc
        if not program:
            raise RouteError("rd_start", "RustDesk is missing: the antivirus may have removed it.", True)
        users_own = _user32.FindWindowW(self.MAIN_WINDOW, "RustDesk")
        if users_own and self._adopt():
            return
        if users_own and re.search(r"[&#%+]", RUSTDESK_PASS):
            # A RustDesk that is already open gets the request as an address, which garbles these.
            raise RouteError("rd_start", "Close the RustDesk window and try again.", True)
        try:
            self._prepare()
            self.proc = subprocess.Popen(
                [program, "--port-forward", self.peer(), "--password", RUSTDESK_PASS],
                cwd=os.path.dirname(program), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "RUSTDESK_APPNAME": "rustdesk.exe",
                     "DISABLE_RUSTDESK_RESTORE_WINDOW_POSITION": "1"})
        except (OSError, ValueError) as exc:
            raise RouteError("rd_start", f"RustDesk could not be started: {exc}", True) from exc
        self.job.add(self.proc)
        threading.Thread(target=self._tidy_windows, args=(self.proc,), daemon=True).start()
        end = time.monotonic() + self.START_TIMEOUT
        while not self.running():
            if stopped() or time.monotonic() > end:
                self.stop()
                raise RouteError("rd_start", "RustDesk does not start. If you already have it open, "
                                             "close it and try again.", True)
            time.sleep(0.05)

    def _tidy_windows(self, proc: subprocess.Popen) -> None:
        """Keep the tunnel window hidden: RustDesk shows it by itself at startup."""
        end = time.monotonic() + 15
        while time.monotonic() < end and proc.poll() is None:
            for hwnd, kind, title in windows_of(proc.pid):
                if kind == self.TUNNEL_WINDOW != self.shown and _user32.IsWindowVisible(hwnd):
                    _user32.ShowWindowAsync(hwnd, SW_HIDE)
                elif kind == self.MAIN_WINDOW and title == "RustDesk":
                    # With the original title, people opening their own RustDesk would see this
                    # one come up instead.
                    set_window_title(hwnd, f"RustDesk ({APP_NAME})")
            time.sleep(0.02)

    def _windows(self, kind: str) -> list[int]:
        pid = self.owner() or (self.proc.pid if self.proc else 0)
        return [hwnd for hwnd, found, _ in windows_of(pid) if found == kind] if pid else []

    def visible(self, kind: str) -> bool:
        return any(_user32.IsWindowVisible(hwnd) for hwnd in self._windows(kind))

    def show(self, kind: str = TUNNEL_WINDOW) -> bool:
        self.shown = kind
        for hwnd in self._windows(kind):
            _user32.ShowWindowAsync(hwnd, SW_SHOW)
            focus_window(hwnd)
            return True
        return False

    def can_hide(self) -> bool:
        return bool(self.shown and self.proc and self.proc.poll() is None)

    def hide(self) -> None:
        self.shown = ""
        if self.proc and self.proc.poll() is None:
            for hwnd, _, _ in windows_of(self.proc.pid):
                if _user32.IsWindowVisible(hwnd):
                    _user32.ShowWindowAsync(hwnd, SW_HIDE)

    def stop(self) -> None:
        """Close our RustDesk, never the user's, and give back the tunnels set aside."""
        proc, self.proc = self.proc, None
        self.shown = ""
        if proc and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
        self._put_back()


class Route:
    """Finds how to reach the SSH server: directly if it answers, otherwise inside RustDesk.

    There is one for all the tunnels, which call it from their threads, one at a time.
    """
    DIRECT_TIMEOUT = 4
    DIRECT_VALID = 30           # seconds during which a successful direct attempt is not repeated
    SHOW_AFTER = 25             # after this silence RustDesk is waiting for a person
    LOGIN_TIMEOUT = 170         # the server drops whoever has not logged in after 180 s

    def __init__(self, job: "ChildJob"):
        self.rustdesk = RustDesk(job)
        self.signing_in = False
        self._turn = threading.Lock()
        self._inside: set = set()               # tunnels now passing through RustDesk
        self._direct_until = 0.0
        self._best = 0                          # target that answered last time
        self._signed_in = ""                    # token of a sign-in made since the program started

    def address(self, who, stopped, say, log) -> tuple[str, int]:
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
            address = self._find(stopped, say, log)
            if address in [("127.0.0.1", port) for port in self.rustdesk.ports]:
                self._inside.add(who)
            return address
        finally:
            self._turn.release()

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
                rustdesk.start(stopped)
            end = time.monotonic() + 10
            while not rustdesk.visible(window) and time.monotonic() < end and not stopped():
                rustdesk.show(window)
                time.sleep(0.2)
            # Closing its window only hides it. A minimised one still counts as visible.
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
            if page is not None and not rustdesk.running():
                rustdesk.open_on(page)
            self.signing_in = False
            self._turn.release()

    def _find(self, stopped, say, log) -> tuple[str, int]:
        direct = REMOTE_HOST, SSH_PORT
        if not RUSTDESK_ID:
            return direct
        rustdesk = self.rustdesk
        reused = rustdesk.running()
        if not reused:
            owner = listening_ports().get(RUSTDESK_MANUAL_PORT)
            if owner and os.path.basename(process_path(owner)).lower() == "rustdesk.exe" \
                    and ssh_answer("127.0.0.1", RUSTDESK_MANUAL_PORT, 10, lambda _: not stopped()) == "ssh":
                log(f"using the tunnel already open in RustDesk on port {RUSTDESK_MANUAL_PORT}")
                return "127.0.0.1", RUSTDESK_MANUAL_PORT
            if time.monotonic() < self._direct_until:
                return direct
            if ssh_answer(*direct, self.DIRECT_TIMEOUT, lambda _: not stopped()) == "ssh":
                self._direct_until = time.monotonic() + self.DIRECT_VALID
                return direct
            if stopped():
                raise RouteError("stopped", "")
            log("the server does not answer directly: going through RustDesk")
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

        order = sorted(range(len(RUSTDESK_TARGETS)), key=lambda i: i != self._best)
        inside = False                  # RustDesk on the server let us in
        try:
            for i in order:
                host, port = RUSTDESK_TARGETS[i]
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
            raise RouteError("rd_offline", f"RustDesk does not know the ID {RUSTDESK_ID}: compare it with the "
                             "one RustDesk shows on the server.", True)
        if re.search(r"offline|not exist", reason, re.IGNORECASE):
            raise RouteError("rd_offline", f"The server is not online in RustDesk (ID {RUSTDESK_ID}): "
                             "it may be off, or RustDesk may not be running there.", True)
        parts = [part.strip() for part in reason.splitlines() if part.strip()] or ["no reason given"]
        # The public server opens every refusal with the same sentence: the reason is the next one.
        general = len(parts) > 1 and re.match(r"the connection is not allowed", parts[0], re.IGNORECASE)
        hint = " Check your Internet connection." if re.search(r"os error|^Failed to connect to ", reason) else ""
        raise RouteError("rd_network", f"RustDesk cannot connect: {parts[bool(general)].rstrip('. ')}.{hint}", True)


# ───────────────────────── SSH connection ─────────────────────────
def write_password_file(plink: str, password: str) -> str:
    """With -pwfile the password does not show up in the Windows process list.

    PuTTY versions before 0.77 only know -pw: for those the answer is empty.
    """
    if file_version(plink) < (0, 77):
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
    if prepare_putty_session():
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
                 login=lambda: (SSH_USER, SSH_PASS)):
        self.disp, self.port, self.plink = disp, port_for(disp), plink
        self.endpoint = REMOTE_HOST, SSH_PORT       # where plink connects: it depends on the route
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
        owner = listening_ports().get(self.port)
        if owner is not None:
            program = os.path.basename(process_path(owner)) or "another program"
            return Failure("port", f"Port {self.port} is already taken by {program}."), output, 0
        if not self._route:
            return self._connect(output)
        try:
            self.endpoint = self._route.address(
                self, self.stopped, lambda text: self._status(CONNECTING, detail=text), self._log)
            return self._connect(output)
        except RouteError as exc:
            return exc.failure, output, 0
        finally:
            self._route.leave(self)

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
                    creationflags=CREATE_NO_WINDOW)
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
    options: tuple[str, ...]    # for TightVNC Viewer
    mbit: int                   # with compression: most bandwidth used, in Mbit/s
    quality: int                # with compression: 18 = nearly perfect, 30 = lighter


# "slow" has the values of the original programs, for both ways of seeing a display.
PROFILES = {
    "slow": Profile("Slow line", ("-encoding=zrle", "-compressionlevel=9", "-jpegimagequality=3"), 8, 23),
    "normal": Profile("Normal line", ("-encoding=tight", "-compressionlevel=6", "-jpegimagequality=6"), 15, 21),
    "fast": Profile("Fast line", ("-encoding=tight", "-compressionlevel=1", "-jpegimagequality=9"), 30, 19),
}


@dataclass
class Screen:
    """An open window on a display."""
    compressed: bool            # the compressed video, or else TightVNC
    proc: subprocess.Popen
    started: float
    place: tuple | None = None  # where the window has to go, until it gets there
    placed: float = 0.0         # when it was first put there


# Main window of TightVNC (False) and of the compressed video (True), to swap one for the other.
WINDOW_CLASS = {False: "tvnviewer-session-window", True: "pygame"}


def viewer_command(viewer: str, disp: int, profile: Profile, view_only: bool,
                   fullscreen: bool, fit: bool = False) -> list[str]:
    # VNC only looks at the first 8 characters of the password. By passing just those, the whole
    # password, which is also the SSH one, does not show up in the process list.
    cmd = [viewer, "-host=localhost", f"-port={port_for(disp)}", f"-password={SSH_PASS[:8]}",
           *profile.options,
           "-copyrect=yes", "-mousecursor=local", f"-scale={'auto' if fit else 100}",
           "-useclipboard=yes"]
    if file_version(viewer) >= (4,):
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
    """Another copy of this program that only shows a video: see `run_video`."""
    program = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    return [*program, "--video", json.dumps(options)]


class RemoteCommand:
    """A command running on the server through plink, for the compressed video."""

    # plink's own lines once the command has started: they say nothing about the command.
    CHATTER = re.compile(r"(Session|Server|Remote side) sent |Sent EOF|Main session channel closed|"
                         r"All channels closed|Disconnected|FATAL ERROR|Remote side unexpectedly|"
                         r"(Initiating|Received) (key|new)|Re-?key", re.IGNORECASE)

    def __init__(self, options: dict, script: str, user: str):
        self._job = ChildJob()              # however this process ends, plink ends too
        self._output = PlinkOutput(0)
        login = user, Settings(Path(options["settings"])).password(user)
        self._password_file = write_password_file(options["plink"], login[1])
        try:
            self._proc = subprocess.Popen(
                [*ssh_command(options["plink"], options["host"], options["port"], options["host_key"],
                              login, self._password_file, "-v"), script],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=CREATE_NO_WINDOW)
        except OSError:
            forget_password_file(self._password_file)
            raise
        self._job.add(self._proc)
        self.stdout = self._proc.stdout

    def messages(self):
        """The lines the command writes on stderr, without plink's."""
        started = False
        for raw in self._proc.stderr:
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
        if self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait()
        forget_password_file(self._password_file)


def run_video(options: dict) -> int:
    """The process of a video window. It lives apart because pygame wants a main thread of its own.

    Returns WITHOUT_COMPRESSION if it failed and the user wants to see the display anyway."""
    from video_window import VideoError, VideoOptions, VideoWindow

    disp = options["disp"]
    try:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass
        VideoWindow(
            VideoOptions(disp, options["vnc_port"], SSH_PASS[:8], options["name"], options["mbit"],
                         options["quality"], options["fullscreen"], options["view_only"],
                         options["user"], tuple(options["users"])),
            options["vnc_port"], lambda script, user: RemoteCommand(options, script, user)).run()
    except (VideoError, OSError) as exc:
        MB_YESNO, MB_ICONWARNING, MB_SETFOREGROUND, IDYES = 0x4, 0x30, 0x10000, 6
        if _user32.MessageBoxW(None, f"{exc}\n\nOpen the display without compression?", f"Display :{disp}",
                               MB_YESNO | MB_ICONWARNING | MB_SETFOREGROUND) == IDYES:
            return WITHOUT_COMPRESSION
    return 0


# ───────────────────────── Window ─────────────────────────
COLORS = {
    "bg": "#f2f4f7", "card": "#ffffff", "line": "#d9dee5",
    "text": "#18212d", "muted": "#566273",
    "accent": "#1d5fbf", "accent_hover": "#174e9e", "accent_off": "#a9bfe0",
    "hover": "#e9edf3",
    "idle": "#a3adba", "ok": "#1a7f4b", "busy": "#b26a00", "error": "#b3261e",
}


def apply_style(root: tk.Misc) -> None:
    c = COLORS
    style = ttk.Style(root)
    style.theme_use("clam")
    root.configure(bg=c["bg"])
    style.configure(".", background=c["bg"], foreground=c["text"], font=("Segoe UI", 10),
                    bordercolor=c["line"], lightcolor=c["card"], darkcolor=c["card"],
                    focuscolor=c["accent"])
    style.configure("Card.TFrame", background=c["card"])
    style.configure("Border.TFrame", background=c["line"])
    for name, extra in {
        "Title.TLabel": {"font": ("Segoe UI Semibold", 15)},
        "Muted.TLabel": {"foreground": c["muted"], "font": ("Segoe UI", 9)},
        "Card.TLabel": {"background": c["card"]},
        "Name.TLabel": {"background": c["card"], "font": ("Segoe UI Semibold", 11)},
        "Status.TLabel": {"background": c["card"], "foreground": c["muted"]},
        "Column.TLabel": {"background": c["card"], "foreground": c["muted"], "font": ("Segoe UI", 9)},
        "Error.TLabel": {"background": c["card"], "foreground": c["error"]},
    }.items():
        style.configure(name, **extra)

    style.configure("TButton", background=c["card"], padding=(10, 5), borderwidth=1, relief="solid",
                    anchor="center")
    style.map("TButton",
              background=[("disabled", c["bg"]), ("active", c["hover"])],
              foreground=[("disabled", c["idle"])],
              bordercolor=[("focus", c["accent"])])
    style.configure("Primary.TButton", background=c["accent"], foreground="#ffffff",
                    bordercolor=c["accent"], lightcolor=c["accent"], darkcolor=c["accent"])
    style.map("Primary.TButton",
              background=[("disabled", c["accent_off"]), ("active", c["accent_hover"])],
              foreground=[("disabled", "#ffffff")],
              bordercolor=[("focus", c["text"])])
    style.configure("More.TButton", padding=(4, 5), width=3)
    # A choice among a few buttons, always all in sight: the pressed one is the current one.
    style.configure("Choice.Toolbutton", background=c["card"], padding=(10, 4), borderwidth=1,
                    relief="solid", anchor="center")
    style.map("Choice.Toolbutton",
              background=[("selected", c["accent"]), ("active", c["hover"])],
              foreground=[("selected", "#ffffff")],
              bordercolor=[("focus", c["text"]), ("selected", c["accent"])],
              lightcolor=[("selected", c["accent"])], darkcolor=[("selected", c["accent"])],
              relief=[("selected", "solid")])
    # The tick of "clam" is an X, which reads as a no: the Windows one is used instead.
    style.element_create("Native.indicator", "from", "vista", "Checkbutton.indicator")
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Native.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nswe"})]})]})])
    style.configure("TCheckbutton", padding=(0, 2))
    style.map("TCheckbutton", background=[("active", c["bg"])])
    style.element_create("Native.radio", "from", "vista", "Radiobutton.indicator")
    style.layout("TRadiobutton", [("Radiobutton.padding", {"sticky": "nswe", "children": [
        ("Native.radio", {"side": "left", "sticky": ""}),
        ("Radiobutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Radiobutton.label", {"sticky": "nswe"})]})]})])
    style.configure("TRadiobutton", padding=(0, 2))
    style.map("TRadiobutton", background=[("active", c["bg"])])

    # The switch next to each "Open screen" button.
    root.switches = [make_switch(root, color, on) for color, on in ((c["idle"], False), (c["accent"], True))]
    style.element_create("Switch.indicator", "image", root.switches[0], ("selected", root.switches[1]))
    style.layout("Switch.TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Switch.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nswe"})]})]})])
    style.configure("Switch.TCheckbutton", background=c["card"], padding=(0, 2))
    style.map("Switch.TCheckbutton", background=[("active", c["card"])])

    style.configure("TMenubutton", background=c["card"], padding=(8, 2), borderwidth=1, relief="solid",
                    arrowcolor=c["muted"], font=("Segoe UI Semibold", 10))
    style.map("TMenubutton", background=[("active", c["hover"])], bordercolor=[("focus", c["accent"])])


def make_switch(root: tk.Misc, color: str, on: bool) -> tk.PhotoImage:
    """A pill with a white knob, on the right when it is on."""
    height = max(12, round(root.winfo_fpixels("1i") / 96 * 16))
    width, gap, radius = height * 2 - height // 4, height // 7 + 1, height / 2
    knob = width - radius if on else radius
    card, pill = ([int(value[i:i + 2], 16) for i in (1, 3, 5)] for value in (COLORS["card"], color))

    def share(x: float, y: float, center: float, size: float) -> float:
        """How much of the pixel is inside the circle: the edge comes out smooth."""
        return min(1.0, max(0.0, size + 0.5 - ((x - center) ** 2 + (y - radius) ** 2) ** 0.5))

    image = tk.PhotoImage(master=root, width=width + height // 2, height=height)   # some room before the text
    rows = []
    for y in range(height):
        row = []
        for x in range(width + height // 2):
            px, py = x + 0.5, y + 0.5
            inside = share(px, py, min(max(px, radius), width - radius), radius)
            white = share(px, py, knob, radius - gap)
            mixed = (round((b * (1 - inside) + p * inside) * (1 - white) + 255 * white) for b, p in zip(card, pill))
            row.append("#%02x%02x%02x" % tuple(mixed))
        rows.append("{" + " ".join(row) + "}")
    image.put(" ".join(rows))
    return image


def make_icon(root: tk.Misc) -> tk.PhotoImage:
    """A screen with a green dot inside: no icon file to carry around."""
    icon = tk.PhotoImage(master=root, width=32, height=32)
    icon.put(COLORS["accent"], to=(2, 5, 30, 24))
    icon.put("#ffffff", to=(4, 7, 28, 22))
    icon.put(COLORS["accent"], to=(13, 24, 19, 27))
    icon.put(COLORS["accent"], to=(9, 27, 23, 29))
    for y, half in enumerate((2, 4, 4, 5, 5, 5, 5, 4, 4, 2)):
        icon.put(COLORS["ok"], to=(16 - half, 10 + y - 1, 16 + half, 10 + y))
    return icon


def duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "for less than a minute"
    if minutes < 60:
        return f"for {minutes} min"
    return f"for {minutes // 60} h {minutes % 60:02d} min"


class Row:
    """A row of the window: a display with its status and its buttons."""

    def __init__(self, app: "TunnelManagerApp", parent: ttk.Frame, index: int, disp: int):
        self.app, self.disp = app, disp
        px = app.px
        pad = {"pady": px(9)}
        ttk.Frame(parent, style="Border.TFrame", height=1).grid(    # row 0 has the titles of the columns
            row=index * 2 + 1, column=0, columnspan=7, sticky="ew")
        line = index * 2 + 2

        size = px(12)
        self.dot = tk.Canvas(parent, width=size, height=size, bg=COLORS["card"], highlightthickness=0)
        self.dot_id = self.dot.create_oval(1, 1, size - 2, size - 2, outline="", fill=COLORS["idle"])
        self.dot.grid(row=line, column=0, padx=(px(14), px(8)), **pad)

        self.name = ttk.Label(parent, style="Name.TLabel")
        self.name.grid(row=line, column=1, sticky="w", padx=(0, px(14)), **pad)

        self.text = ttk.Label(parent, style="Status.TLabel", justify="left")
        self.text.grid(row=line, column=2, sticky="ew", **pad)
        self.text.bind("<Configure>", lambda e: self.text.configure(wraplength=max(e.width, 60)))

        self.screen = ttk.Button(parent, text="Open screen", style="Primary.TButton", width=12,
                                 command=lambda: app.open_screen(disp))
        self.screen.grid(row=line, column=3, padx=(px(10), px(8)), **pad)
        self.compression = tk.BooleanVar(parent, app.compressed(disp))
        self.switch = ttk.Checkbutton(parent, text="Compression", style="Switch.TCheckbutton",
                                      variable=self.compression, command=lambda: app.compression_clicked(disp))
        self.switch.grid(row=line, column=4, padx=(0, px(14)), **pad)
        self.tunnel = ttk.Button(parent, width=12, command=lambda: app.toggle_tunnel(disp))
        self.tunnel.grid(row=line, column=5, **pad)
        self.more = ttk.Button(parent, text="⋯", style="More.TButton", command=self.open_menu)
        self.more.grid(row=line, column=6, padx=(px(6), px(12)), **pad)

    def open_menu(self) -> None:
        app, disp = self.app, self.disp
        menu = tk.Menu(self.more, tearoff=False)
        menu.add_command(label="Rename…", command=lambda: app.rename(disp))
        menu.add_command(label="Restart tunnel", command=lambda: app.restart_tunnel(disp),
                         state="normal" if app.is_active(disp) else "disabled")
        menu.add_command(label=f"Copy the address localhost:{port_for(disp)}",
                         command=lambda: app.copy(f"localhost:{port_for(disp)}"))
        menu.tk_popup(self.more.winfo_rootx(), self.more.winfo_rooty() + self.more.winfo_height())
        menu.grab_release()

    def render(self) -> None:
        app, disp = self.app, self.disp
        name = app.settings["names"].get(str(disp), "")
        self.name.configure(text=f"Display :{disp}" + (f"  {name}" if name else ""))

        color, text, button, enabled, error = app.describe(disp)
        self.dot.itemconfigure(self.dot_id, fill=COLORS[color])
        self.text.configure(text=text, style="Error.TLabel" if error else "Status.TLabel")
        self.tunnel.configure(text=button, state="normal" if enabled else "disabled")


class TunnelManagerApp:
    POLL_MS, TICK_MS = 100, 1000
    START_TIME = 15             # seconds a screen may take to show its window
    OTHER_TUNNELS = ("putty.exe", "ssh.exe", "rustdesk.exe")    # they open tunnels too, but are not ours to close

    def __init__(self, master: tk.Tk, settings: Settings | None = None):
        self.master = master
        self.settings = settings or Settings()
        self.job = ChildJob()
        self.route = Route(self.job)
        self.events: queue.Queue = queue.Queue()
        self.sessions: dict[int, Session] = {}
        self.status = {d: Status(CLOSED) for d in DISPLAYS}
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

        master.title(APP_NAME)
        self.icon = make_icon(master)
        master.iconphoto(True, self.icon)
        apply_style(master)
        self.scale = master.winfo_fpixels("1i") / 96
        self.timers = {}
        self._build()
        self.scan_ports()
        self.render()
        self._restore_window()
        master.bind("<Configure>", self._window_moved)
        master.protocol("WM_DELETE_WINDOW", self.quit)
        self._repeat("pump", self.POLL_MS, self._pump)
        self._repeat("tick", self.TICK_MS, self._rescan)
        if missing_tools(self.settings):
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
        outer = ttk.Frame(self.master, padding=px(16))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        head = ttk.Frame(outer)
        head.grid(row=0, column=0, sticky="ew", pady=(0, px(12)))
        head.columnconfigure(0, weight=1)
        ttk.Label(head, text=APP_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        account = ttk.Frame(head)
        account.grid(row=1, column=0, sticky="w", pady=(px(4), 0))
        ttk.Label(account, text="User", style="Muted.TLabel").grid(row=0, column=0, padx=(0, px(6)))
        self.user_button = ttk.Menubutton(account)
        self.user_button.grid(row=0, column=1)
        self.user_menu = tk.Menu(self.user_button, tearoff=False, postcommand=self._fill_user_menu)
        self.user_button.configure(menu=self.user_menu)
        self.user_var = tk.StringVar(self.master)
        self.address = ttk.Label(account, style="Muted.TLabel")
        self.address.grid(row=0, column=2, padx=(px(6), 0))
        self.rustdesk_button = ttk.Button(head, width=14, command=self.toggle_rustdesk)
        self.rustdesk_button.grid(row=0, column=1, rowspan=2, padx=(px(14), px(6)))
        ttk.Button(head, text="Required programs…", command=self.open_setup).grid(
            row=0, column=2, rowspan=2)

        border = ttk.Frame(outer, style="Border.TFrame", padding=1)
        border.grid(row=1, column=0, sticky="ew")
        border.columnconfigure(0, weight=1)
        card = ttk.Frame(border, style="Card.TFrame")
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(2, weight=1, minsize=px(250))
        for column, span, text, left in ((0, 2, "Virtual display on the server", 14), (2, 1, "Status", 0),
                                         (3, 2, "Its screen", 10), (5, 2, "SSH tunnel", 0)):
            title = ttk.Label(card, text=text, style="Column.TLabel")
            title.grid(row=0, column=column, columnspan=span, sticky="w", padx=(px(left), px(14)), pady=px(6))
            if column == 0:
                self.names_title = title
        self.rows = {d: Row(self, card, i, d) for i, d in enumerate(DISPLAYS)}

        actions = ttk.Frame(outer)
        actions.grid(row=2, column=0, sticky="ew", pady=(px(12), 0))
        actions.columnconfigure(2, weight=1)
        self.start_all_button = ttk.Button(actions, text="Open all tunnels", command=self.start_all)
        self.start_all_button.grid(row=0, column=0)
        self.stop_all_button = ttk.Button(actions, text="Close all tunnels", command=self.stop_all)
        self.stop_all_button.grid(row=0, column=1, padx=px(6))
        self.auto_var = tk.BooleanVar(value=self.settings["auto_reconnect"])
        ttk.Checkbutton(actions, text="Reconnect by itself if the line drops", variable=self.auto_var,
                        command=self._auto_reconnect_changed).grid(row=0, column=3, sticky="e")

        speed = ttk.Frame(outer)
        speed.grid(row=3, column=0, sticky="ew", pady=(px(12), 0))
        ttk.Label(speed, text="Speed").grid(row=0, column=0, padx=(0, px(8)))
        chosen = self.settings["profile"]
        self.speed_var = tk.StringVar(value=chosen if chosen in PROFILES else "slow")
        self.speed_buttons = {}
        for i, (key, profile) in enumerate(PROFILES.items()):
            button = ttk.Radiobutton(speed, text=profile.title, value=key, variable=self.speed_var,
                                     style="Choice.Toolbutton", width=12, command=self._speed_chosen)
            button.grid(row=0, column=1 + i, padx=(0, px(4)))
            self.speed_buttons[key] = button

        options = ttk.Frame(outer)
        options.grid(row=4, column=0, sticky="ew", pady=(px(10), 0))
        options.columnconfigure(3, weight=1)
        self.view_only_var = tk.BooleanVar(value=self.settings["view_only"])
        self.fullscreen_var = tk.BooleanVar(value=self.settings["fullscreen"])
        self.fit_var = tk.BooleanVar(value=self.settings["fit"])
        for i, (text, key, var) in enumerate((("View only", "view_only", self.view_only_var),
                                              ("Full screen", "fullscreen", self.fullscreen_var),
                                              ("Fit to monitor", "fit", self.fit_var))):
            ttk.Checkbutton(options, text=text, variable=var,
                            command=lambda key=key, var=var: self._save(key, var.get())
                            ).grid(row=0, column=i, padx=(0, px(14)))
        self.log_button = ttk.Button(options, text="Show log", width=9, command=self.toggle_log)
        self.log_button.grid(row=0, column=4, sticky="e", padx=(px(14), 0))

        self.log_frame = ttk.Frame(outer)
        self.log_frame.columnconfigure(0, weight=1)
        self.log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(self.log_frame, height=11, width=40, wrap="word", state="disabled",
                                font=("Consolas", 9), relief="flat", bg=COLORS["card"],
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

        self.master.update_idletasks()
        self.base_width = self.master.winfo_reqwidth()
        self.rows_width = border.winfo_reqwidth() + 2 * px(16) - self._names_width()
        self.shown = None

    def _names_width(self) -> int:
        """Of the first two columns: the dots and the names, under their title."""
        px, rows = self.px, self.rows.values()
        return max(self.names_title.winfo_reqwidth() + 2 * px(14),
                   *(row.dot.winfo_reqwidth() + row.name.winfo_reqwidth() + 2 * px(14) + px(8) for row in rows))

    def _fit(self) -> None:
        """Update the smallest size: long names and messages must not cover the buttons."""
        self.master.update_idletasks()
        height = self.master.winfo_reqheight()
        if self.log_open:           # the log can shrink, the rest cannot
            height -= self.log_frame.winfo_reqheight() - self.px(120)
        self.master.minsize(max(self.base_width, self.rows_width + self._names_width()), height)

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
        if event.widget is self.master:
            self._later("window", 800, self._save_window)

    def _save_window(self) -> None:
        master, saved = self.master, {**self.settings["window"], "log": self.log_open}
        state = master.state()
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
        if place:
            x, y = map(int, place.groups())
            title = wintypes.RECT(x + self.px(40), y, x + self.px(240), y + self.px(24))
            MONITOR_DEFAULTTONULL = 0
            if _user32.MonitorFromRect(ctypes.byref(title), MONITOR_DEFAULTTONULL):
                geometry += place.group()
        if geometry:
            master.geometry(geometry)
        if saved.get("zoomed") is True:
            master.state("zoomed")

    def _auto_reconnect_changed(self) -> None:
        self._save("auto_reconnect", self.auto_var.get())
        if not self.auto_var.get():
            for disp, st in self.status.items():
                if st.state == WAITING:
                    self.close_tunnel(disp)
                    self.status[disp] = Status(FAILED, detail=st.detail)
            self.render()

    def _speed_chosen(self) -> None:
        key = self.speed_var.get()
        if key == self.settings["profile"]:
            return
        self._save("profile", key)
        self._reopen(d for d in DISPLAYS if self._screen(d))

    def compressed(self, disp: int) -> bool:
        return self.settings["compression"].get(str(disp)) is not False     # on until it is turned off

    def set_compression(self, disp: int, on: bool) -> None:
        self._save("compression", {**self.settings["compression"], str(disp): on})
        self.rows[disp].compression.set(on)

    def compression_clicked(self, disp: int) -> None:
        on = self.rows[disp].compression.get()
        self.set_compression(disp, on)
        if self._screen(disp):
            if self._can_open(disp):
                self._reopen([disp])
            else:
                self.set_compression(disp, not on)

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
        if user and user not in SSH_USERS:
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
            self.log(f"user name: {name}")
            if before:
                self._reconnect()
        self.render()

    def remove_user(self, name: str) -> None:
        self._save("users", [other for other in self.settings["users"] if other != name])
        self._save("passwords", {k: v for k, v in self.settings["passwords"].items() if k != name})
        self.use_user(SSH_USER)

    def _reconnect(self) -> None:
        """Open the tunnels again with the new user name or password, one at a time as in `start_all`."""
        active = [d for d in DISPLAYS if self.is_active(d)]
        queued = [d for d in self.start_queue if d not in active]
        self.start_queue = []
        screens = {d: self._screen(d) or self.open_next.get(d) for d in active
                   if self._screen(d) or d in self.open_next}
        for screen in filter(None, screens.values()):
            screen.place = screen.place or window_place(screen.proc.pid)
        for disp in active:
            self.close_tunnel(disp)
        self.open_next.update(screens)
        self.start_queue = active + queued
        self._start_next()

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
        passwords = {k: v for k, v in self.settings["passwords"].items() if k != user}
        if password:
            passwords[user] = encrypt(password)
        self._save("passwords", passwords)
        return True

    def _ask_password(self) -> None:
        """The server refused the user name or the password."""
        if self.password_open:
            return
        self.password_open = True
        user = self.settings.login()[0]
        try:
            given = self._ask_new_password(
                f"The server refuses {user} with this password.\n\n"
                f"If {user} has a password of its own, type it here. Windows keeps it encrypted, and only\n"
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
            return "ok", f"Tunnel open {duration(now - st.when)}.{screen}", "Close tunnel", True, False
        if st.state == WAITING:
            left = max(0, round(st.when - now))
            return "busy", f"{st.detail} Trying again in {left} s.", "Close tunnel", True, False
        if disp in self.foreign:
            path = process_path(self.foreign[disp])
            program = os.path.basename(path) or "another program"
            if program.lower() == PLINK.exe:
                return ("ok", f"Tunnel already open outside this window.{screen}",
                        "Close tunnel", True, False)
            if program.lower() in self.OTHER_TUNNELS:
                return "ok", f"Tunnel already open with {program}.{screen}", "Close tunnel", False, False
            return ("error", f"Port {port_for(disp)} is taken by {program}. If it is a tunnel "
                    "you opened, Open screen works all the same.", "Open tunnel", False, True)
        if st.state == FAILED:
            return "error", st.detail, "Try again", True, True
        if disp in self.start_queue:
            return "idle", "Queued.", "Open tunnel", True, False
        return "idle", "Tunnel closed.", "Open tunnel", True, False

    def render(self) -> None:
        for row in self.rows.values():
            row.render()
        rustdesk = self.route.rustdesk
        through = rustdesk.proc is not None
        self.user_button.configure(text=self.settings.user() or "Choose…")
        self.address.configure(text=f"on {REMOTE_HOST}, port {SSH_PORT}"
                                    + (", through RustDesk" if through else ""))
        if through:
            hide = rustdesk.can_hide() and not self.route.signing_in
            self.rustdesk_button.configure(text="Hide RustDesk" if hide else "Show RustDesk")
            self.rustdesk_button.grid()
        else:
            self.rustdesk_button.grid_remove()
        active = any(self.is_active(d) for d in DISPLAYS)
        startable = any(not self.is_active(d) and d not in self.foreign for d in DISPLAYS)
        self.start_all_button.configure(state="normal" if startable else "disabled")
        self.stop_all_button.configure(state="normal" if active or self.start_queue else "disabled")
        shown = [(row.name.cget("text"), row.text.cget("text")) for row in self.rows.values()]
        if shown != self.shown:
            self.shown = shown
            self._fit()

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
        if not plink or not (self.settings.user() or self.ask_user()):
            self.open_next.pop(disp, None)
            self.start_queue.clear()
            if not plink:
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
        if os.path.basename(process_path(pid)).lower() != PLINK.exe:
            self.render()
            return
        if messagebox.askokcancel(
                APP_NAME,
                f"Tunnel :{disp} was opened by another plink (process {pid}), not by this window."
                "\n\nClose it? Whoever is using it will be disconnected.",
                icon="warning", default="cancel", parent=self.master):
            # The question may stay open for long: check again who is on the port.
            if listening_ports().get(port_for(disp)) == pid and not terminate_pid(pid):
                messagebox.showerror(APP_NAME, "Windows does not let me close that process.",
                                     parent=self.master)
            self.timers["rescan"] = self.master.after(300, self._rescan)

    def _rescan(self) -> None:
        self.scan_ports()
        if not self.login_waiting and not self.key_waiting and self.events.empty() \
                and not any(s.alive() for s in self.sessions.values()):
            self.route.close_if_idle()
        self.render()

    def scan_ports(self) -> None:
        """Look for whoever holds the ports of the displays that were not opened from here."""
        busy = listening_ports()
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

        When the tunnel is gone it is of no use: TightVNC does not reconnect, it would only leave an
        error to dismiss by hand.
        """
        screen = self._screen(disp)
        self.screens.pop(disp, None)
        if screen:
            screen.place = screen.place or window_place(screen.proc.pid)
            screen.proc.kill()
        return screen

    def _can_open(self, disp: int) -> bool:
        """Is there what it takes to open this display, with or without compression?"""
        if self.compressed(disp):
            problem = ""
            if video_libraries_missing():
                problem = ("Compression needs two Python libraries. Install them with:\n\n"
                           "py -m pip install av pygame-ce\n\nThe .exe already has them inside.")
            elif disp in self.foreign:
                problem = (f"Tunnel :{disp} was opened by another program. Compression also needs the SSH "
                           "connection: to use it, close that tunnel first.")
            if not problem:
                return True
            if not messagebox.askyesno(APP_NAME, problem + "\n\nOpen the display without compression?",
                                       parent=self.master):
                return False
            self.set_compression(disp, False)
        if not find_tool(VIEWER, self.settings):
            self.open_setup()
            return False
        return True

    def open_screen(self, disp: int) -> None:
        screen = self._screen(disp)
        if screen and (focus_window_of(screen.proc.pid) or time.monotonic() - screen.started < self.START_TIME):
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
            if compressed:
                host, port = self.sessions[disp].endpoint
                proc = subprocess.Popen(video_command({
                    "disp": disp, "vnc_port": port_for(disp), "name": settings["names"].get(str(disp), ""),
                    "plink": self.sessions[disp].plink, "host": host, "port": port,
                    "host_key": settings["host_keys"].get(host_id(), ""),
                    "user": settings.login()[0], "users": settings.users(), "settings": str(settings.path),
                    "mbit": profile.mbit, "quality": profile.quality,
                    "fullscreen": settings["fullscreen"], "view_only": settings["view_only"],
                }), creationflags=CREATE_NO_WINDOW)
                self.job.add(proc)
            else:
                viewer = find_tool(VIEWER, settings)
                if not viewer:
                    self.open_setup()
                    return
                proc = subprocess.Popen(viewer_command(viewer, disp, profile, settings["view_only"],
                                                       settings["fullscreen"], settings["fit"]))
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"The screen of :{disp} could not be opened:\n{exc}",
                                 parent=self.master)
            return
        place = before.place if before else None
        if place and before.compressed != compressed:
            place = WINDOW_CLASS[compressed], place[1]
        self.screens[disp] = Screen(compressed, proc, time.monotonic(), place)
        self.log(f":{disp} opening the screen" + (", compressed" if compressed else ""))
        self.render()

    def _check_screens(self) -> None:
        """Compression failed and the user chose to do without it."""
        for disp, screen in list(self.screens.items()):
            if screen.compressed and screen.proc.poll() == WITHOUT_COMPRESSION:
                del self.screens[disp]
                self.set_compression(disp, False)
                self.open_screen(disp)

    def _place_screens(self) -> None:
        """Put the windows of screens opened again back where they were."""
        now = time.monotonic()
        for screen in (s for s in self.screens.values() if s.place):
            if set_window_place(screen.proc.pid, *screen.place):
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
                if kind == "login":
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
                    f"This is the first time this PC connects to {REMOTE_HOST}.\n\n"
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
                "I open RustDesk, which speaks the language of your Windows:\n"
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
        for secret in (RUSTDESK_PASS, SSH_PASS, self.settings.login()[1]):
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
        if master.state() == "normal":      # when maximized the room is already there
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
        self.closing = True
        for timer in self.timers.values():
            self.master.after_cancel(timer)
        for disp in DISPLAYS:
            if self.is_active(disp):
                self._drop_screen(disp)
        for session in self.sessions.values():
            session.stop()
        for thread in (*self.sessions.values(), self.login_thread):
            if thread:
                thread.join(2)
        self.route.rustdesk.stop()
        self.master.destroy()


def winget_path() -> str:
    """winget, or an empty string if this PC does not have it."""
    alias = os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\WindowsApps\winget.exe")
    return alias if os.path.lexists(alias) else (shutil.which("winget") or "")


def install_command(tool: Tool) -> list[str]:
    return [winget_path(), "install", *tool.winget, "--exact", "--source", "winget", "--silent", "--no-upgrade",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]


def is_registered(name: str) -> bool:
    """Is the program listed among the installed ones, even if its file cannot be found?"""
    uninstall = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, uninstall, 0, winreg.KEY_READ | view) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    sub = winreg.EnumKey(key, i)
                    if name.lower() in _registry_value(key, sub, "DisplayName").lower():
                        return True
        except OSError:
            continue
    return False


def install_tool(tool: Tool, log) -> str:
    """Install the program with winget. Returns the explanation of the error, or ""."""
    if tool is VIEWER and is_registered("TightVNC"):
        # Installing again with only the viewer would remove the server from those who use it.
        return ("it appears to be installed, but tvnviewer.exe cannot be found. Use "
                "\"Choose the file…\", or add the Viewer with TightVNC's installer.")
    try:
        proc = subprocess.Popen(install_command(tool), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=CREATE_NO_WINDOW)
    except OSError as exc:
        return f"winget could not be started ({exc})."
    for raw in proc.stdout:
        # Progress bars use block characters and carriage returns: they are skipped.
        line = raw.decode("utf-8", "replace").split("\r")[-1].strip()
        if re.search(r"\w{2}", line) and not re.search(r"[█▒]", line):
            log(line)
    code = proc.wait() & 0xFFFFFFFF
    if not code:
        return ""
    return INSTALL_ERRORS.get(code, f"winget stopped with error 0x{code:08X}. "
                                    "The details are in the log.")


_CANCELLED = "installation cancelled."
_BLOCKED = "the rules of this PC do not allow the installation: ask its administrator."
_OFFLINE = "it could not be downloaded: check your Internet connection."
INSTALL_ERRORS = {
    0x8A15010C: _CANCELLED, 0x800704C7: _CANCELLED,
    0x8A15003A: _BLOCKED, 0x8A15010F: _BLOCKED,
    0x8A150008: _OFFLINE, 0x8A150045: _OFFLINE, 0x8A15000F: _OFFLINE, 0x8A150107: _OFFLINE,
    0x8A150102: "Windows is already installing something else: try again in a few minutes.",
    0x8A15010A: "the PC has to be restarted first.",
    0x8A150010: "there is no version suitable for this PC.",
}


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
        self.grab_set()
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
        self.grab_set()
        self.focus_set()

    def _build(self) -> None:
        px = self.app.px
        outer = ttk.Frame(self, padding=px(18))
        outer.pack(fill="both", expand=True)
        self.headline = ttk.Label(outer, style="Title.TLabel")
        self.headline.grid(row=0, column=0, sticky="w")
        self.intro = ttk.Label(outer, wraplength=px(520), justify="left")
        self.intro.grid(row=1, column=0, sticky="w", pady=(px(4), px(12)))

        self.cards = {}
        for i, tool in enumerate(TOOLS):
            border = ttk.Frame(outer, style="Border.TFrame", padding=1)
            border.grid(row=2 + i, column=0, sticky="ew", pady=(0, px(8)))
            border.columnconfigure(0, weight=1)
            card = ttk.Frame(border, style="Card.TFrame", padding=px(12))
            card.grid(sticky="ew")
            card.columnconfigure(0, weight=1)
            ttk.Label(card, text=tool.title, style="Name.TLabel").grid(row=0, column=0, sticky="w")
            ttk.Label(card, text=tool.purpose, style="Card.TLabel").grid(row=1, column=0, sticky="w")
            state = ttk.Label(card, style="Status.TLabel", wraplength=px(330), justify="left")
            state.grid(row=2, column=0, sticky="w", pady=(px(4), 0))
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
        for tool in TOOLS:
            state, _ = self.cards[tool.exe]
            path = find_tool(tool, self.app.settings)
            if path and tool is RUSTDESK:
                version = f"Version {version_text(path)}\n{path}" if version_text(path) else \
                    f"Version {RUSTDESK_VERSION}, included in this program: nothing to install."
                state.configure(style="Status.TLabel", text=version + (
                    "\nSigned in." if self.app.route.rustdesk.token() else
                    "\nNot signed in yet: I open it when the server asks for it."))
            elif path:
                state.configure(text=f"Version {version_text(path) or 'unknown'}\n{path}",
                                style="Status.TLabel")
            else:
                state.configure(text="Missing on this PC.", style="Error.TLabel")
        if not missing:
            self.headline.configure(text="Everything is in place")
            self.intro.configure(text="The programs needed to connect are here.")
            self.main.configure(text="Close", command=self.close, state="normal")
        else:
            names = " and ".join(t.title for t in missing)
            self.headline.configure(text="Something is missing")
            if winget_path():
                self.intro.configure(
                    text=f"Connecting requires {names}. I can download and install what is missing with "
                         "winget, the Windows package manager. "
                         + ("Of TightVNC I only add the viewer, not the server; Windows will ask for "
                            "an administrator's confirmation." if VIEWER in missing else ""))
                self.main.configure(text="Install what is missing", command=self.install, state="normal")
            else:
                self.intro.configure(
                    text=f"Connecting requires {names}. This PC does not have winget, so I cannot install "
                         "it from here: download it from the official site, install it and press "
                         "Check again.")
                self.main.configure(text="Open the site", state="normal",
                                    command=lambda: [webbrowser.open(t.site) for t in missing])

    def pick(self, tool: Tool) -> None:
        path = filedialog.askopenfilename(parent=self, title=f"Where is {tool.exe}?",
                                          filetypes=[(tool.exe, tool.exe), ("Programs", "*.exe")])
        if not path:
            return
        if os.path.basename(path).lower() != tool.exe:
            messagebox.showerror("Required programs", f"The file must be called {tool.exe}.", parent=self)
            return
        self.app.settings[tool.key] = os.path.normpath(path)
        self.refresh()

    def install(self) -> None:
        self.busy = True
        for button in (self.main, self.again, *(pick for _, pick in self.cards.values())):
            button.configure(state="disabled")
        self.progress.grid()
        self.progress.start(12)
        threading.Thread(target=self._install_worker, args=(self.missing(),), daemon=True).start()
        self.after(100, self._pump)

    def _install_worker(self, tools: list[Tool]) -> None:
        errors = []
        for tool in tools:
            self.messages.put(("text", f"Installing {tool.title}… it may take a few minutes."))
            error = install_tool(tool, lambda line: self.messages.put(("log", line)))
            # All that counts is whether the program is there now: winget's codes are not enough.
            if not find_tool(tool, self.app.settings):
                errors.append(f"{tool.title}: {error or 'installed, but it cannot be found. Choose the file.'}")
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
        for button in (self.again, *(pick for _, pick in self.cards.values())):
            button.configure(state="normal")
        self.refresh()
        self.progress_text.configure(text="\n".join(errors))
        self.app.render()

    def close(self) -> None:
        if self.busy:
            self.bell()             # winget is at work: closing now would hide the outcome
            return
        self.grab_release()
        self.destroy()


def main() -> None:
    if sys.argv[1:2] == ["--video"]:
        sys.exit(run_video(json.loads(sys.argv[2])))
    _kernel32.CreateMutexW(None, False, r"Local\VncTunnelManager")
    ERROR_ALREADY_EXISTS = 183
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        window = _user32.FindWindowW("TkTopLevel", APP_NAME)
        if window:
            focus_window(window)
            return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)      # sharp text on scaled monitors
    except (AttributeError, OSError):
        pass
    if getattr(sys, "frozen", False):
        # In the .exe, Windows would make plink and TightVNC look for DLLs in the program too.
        _kernel32.SetDllDirectoryW(None)
    root = tk.Tk()
    app = TunnelManagerApp(root)
    root.report_callback_exception = lambda *error: app.log(
        "internal error: " + "".join(traceback.format_exception(*error)).strip())
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:           # started without a console: otherwise it would vanish silently
        ctypes.windll.user32.MessageBoxW(None, traceback.format_exc(), APP_NAME, 0x10)
        raise
