"""What the program asks of Windows. `system_linux.py` has the same functions for Linux."""
from __future__ import annotations

import base64
import ctypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import winreg
import zipfile
from ctypes import wintypes
from pathlib import Path

from drawing import draw_marks  # noqa: F401  (same indicators as on Linux)

EXE = ".exe"
TOOLS = "tools"                             # folder of the programs included
CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "VncTunnelManager"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VncTunnelManager"
RUSTDESK_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "RustDesk"
PASSWORD_KEPT = "Windows keeps it encrypted"
WINDOW_CLASS = "Tk"                         # Tk's own name for our main window
VIDEO_WINDOW_CLASS = "pygame"
PIP = "py -m pip"
POPEN = {"creationflags": 0x08000000}       # CREATE_NO_WINDOW
SW_HIDE, SW_SHOW, SW_RESTORE = 0, 5, 9


# ───────────────────────── Processes and ports ─────────────────────────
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


def listening_ports(ports=None) -> dict[int, int]:
    """TCP ports (IPv4) listening on this PC: port -> PID of the program. All, or only some `ports`."""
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
            found = {socket.ntohs(r.local_port & 0xFFFF): r.pid for r in rows}
            return {port: pid for port, pid in found.items() if ports is None or port in ports}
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

    def close(self) -> None:
        if self._handle:
            _kernel32.CloseHandle(self._handle)
            self._handle = None


# ───────────────────────── Passwords ─────────────────────────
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


def encrypt(user: str, text: str) -> str:
    """Windows encrypts it so that only this account, on this PC, can read it again."""
    return base64.b64encode(_protect(_crypt32.CryptProtectData, text.encode())).decode()


def decrypt(user: str, text: str) -> str:
    return _protect(_crypt32.CryptUnprotectData, base64.b64decode(text)).decode()


def forget(user: str, saved: str) -> None:
    """Nothing to do: the encrypted password was only in the settings."""


# ───────────────────────── Windows on the screen ─────────────────────────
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


def find_window(kind: str, title: str) -> int:
    return _user32.FindWindowW(kind, title) or 0


def is_visible(hwnd) -> bool:
    return bool(_user32.IsWindowVisible(hwnd))


def hide_window(hwnd) -> None:
    _user32.ShowWindowAsync(hwnd, SW_HIDE)


def show_window(hwnd) -> None:
    _user32.ShowWindowAsync(hwnd, SW_SHOW)
    focus_window(hwnd)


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


def on_a_monitor(x: int, y: int, width: int, height: int) -> bool:
    """Is any of this area on a monitor that is there now?"""
    area, MONITOR_DEFAULTTONULL = wintypes.RECT(x, y, x + width, y + height), 0
    return bool(_user32.MonitorFromRect(ctypes.byref(area), MONITOR_DEFAULTTONULL))


def prepare_process(video: bool) -> None:
    """To be called before a process of ours opens its first window."""
    try:            # otherwise Windows enlarges the window as a blurred picture on scaled monitors
        ctypes.windll.shcore.SetProcessDpiAwareness(2 if video else 1)
    except (AttributeError, OSError):
        pass
    if getattr(sys, "frozen", False) and not video:
        # In the .exe, Windows would make plink and TightVNC look for DLLs in the program too.
        _kernel32.SetDllDirectoryW(None)


def own_copy() -> dict:
    """Extra arguments to start another copy of this program."""
    return {}


def ask(title: str, question: str) -> bool:
    """A yes or no question from a process without a window of its own."""
    MB_YESNO, MB_ICONWARNING, MB_SETFOREGROUND, IDYES = 0x4, 0x30, 0x10000, 6
    return _user32.MessageBoxW(None, question, title, MB_YESNO | MB_ICONWARNING | MB_SETFOREGROUND) == IDYES


def show_error(title: str, text: str) -> None:
    _user32.MessageBoxW(None, text, title, 0x10)


def only_instance(title: str) -> bool:
    """False if the program is already open: then its window comes to the front."""
    _kernel32.CreateMutexW(None, False, r"Local\VncTunnelManager")
    ERROR_ALREADY_EXISTS = 183
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        window = find_window("TkTopLevel", title)
        if window:
            focus_window(window)
            return False
    return True


# ───────────────────────── Look ─────────────────────────
def font(size: int, bold: bool = False, fixed: bool = False) -> tuple:
    return "Consolas" if fixed else "Segoe UI Semibold" if bold else "Segoe UI", size


def prepare_look(root, colors: dict) -> None:
    root.tk_setPalette(background=colors["bg"], foreground=colors["text"], activeBackground=colors["hover"],
                       activeForeground=colors["text"], selectColor=colors["accent"],
                       selectBackground=colors["accent"], selectForeground=colors["on_accent"],
                       highlightBackground=colors["bg"], highlightColor=colors["accent"],
                       insertBackground=colors["text"])
    root.option_add("*Entry.background", colors["field"])
    root.option_add("*Menu.background", colors["card"])

    def dark_caption(event):
        window = event.widget
        if not hasattr(window, "wm_frame"):
            return
        try:
            frame = wintypes.HWND(int(window.wm_frame(), 0))
            use_dark = wintypes.BOOL(True)
            # DWMWA_USE_IMMERSIVE_DARK_MODE. Older versions ignore this attribute.
            ctypes.windll.dwmapi.DwmSetWindowAttribute(frame, 20, ctypes.byref(use_dark), ctypes.sizeof(use_dark))
        except (AttributeError, OSError, ValueError):
            pass

    root.bind_class("Tk", "<Map>", dark_caption, add="+")
    root.bind_class("Toplevel", "<Map>", dark_caption, add="+")


# ───────────────────────── RustDesk ─────────────────────────
RUSTDESK_CONFIG, RUSTDESK_LOGS = "config", "log"        # where they are in RUSTDESK_DIR
RUSTDESK_ARCHIVE = "rustdesk-{}.zip"
RUSTDESK_INSTALLED = os.path.join(os.environ.get("ProgramFiles", ""), "RustDesk", "rustdesk.exe")
RUSTDESK_ENV = {"RUSTDESK_APPNAME": "rustdesk.exe", "DISABLE_RUSTDESK_RESTORE_WINDOW_POSITION": "1"}
RUSTDESK_HANDS_OVER = True                  # one started later passes its request to the one already open
RUSTDESK_SIGN_IN = ()                       # the copy with the tunnels can show the main window too
RUSTDESK_MAIN, RUSTDESK_TUNNEL = "FLUTTER_RUNNER_WIN32_WINDOW", "RustdeskMultiWindow"
rustdesk_windows = windows_of


def rustdesk_complete(archive: Path, folder: Path) -> bool:
    """Are all the files of the archive in the folder?"""
    try:
        with zipfile.ZipFile(archive) as files:
            return all(entry.is_dir() or (path := folder / entry.filename).is_file()
                       and path.stat().st_size == entry.file_size for entry in files.infolist())
    except zipfile.BadZipFile as exc:
        raise OSError(exc) from exc


def unpack_rustdesk(archive: Path, folder: Path) -> None:
    try:
        with zipfile.ZipFile(archive) as files:
            files.extractall(folder)
    except zipfile.BadZipFile as exc:
        raise OSError(exc) from exc


# ───────────────────────── Programs ─────────────────────────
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


def tool_places(tool) -> list[str]:
    """Where the program may be, whether or not it is there."""
    places = []
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        places.append(_registry_value(
            root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{tool.exe}", ""))
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if os.environ.get(var):
            places.append(os.path.join(os.environ[var], tool.folder, tool.exe))
    places += [os.path.join(folder, tool.exe) for folder in _search_folders()]
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages"
    places += map(str, packages.glob(f"{tool.winget[1]}_*/**/{tool.exe}"))
    return [place.strip('"') for place in places]


PUTTY_SESSIONS = r"Software\SimonTatham\PuTTY\Sessions"


def prepare_putty_session(name: str, keepalive: int) -> bool:
    """Create the PuTTY session that makes plink check the line regularly.

    Without those messages plink does not notice a dead line (Wi-Fi gone, PC back from sleep) and
    the tunnel looks open forever. They cannot be asked for on the command line: they only exist as
    a session setting. It starts from the user's default settings, which plink would use anyway.
    """
    values = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{PUTTY_SESSIONS}\Default%20Settings") as key:
            for i in range(winreg.QueryInfoKey(key)[1]):
                field, value, kind = winreg.EnumValue(key, i)
                values[field] = (kind, value)
    except OSError:
        pass
    values.pop("HostName", None)        # the server is given on the command line
    values["PingInterval"] = (winreg.REG_DWORD, 0)
    values["PingIntervalSecs"] = (winreg.REG_DWORD, keepalive)
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{PUTTY_SESSIONS}\{name}") as key:
            for field, (kind, value) in values.items():
                winreg.SetValueEx(key, field, 0, kind, value)
    except OSError:
        return False
    return True


PROGRAM_FILES = [("Programs", "*.exe")]
INSTALL_BY_HAND = ("This PC does not have winget, so I cannot install it from here: download it from the "
                   "official site and install it")


def winget_path() -> str:
    """winget, or an empty string if this PC does not have it."""
    alias = os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\WindowsApps\winget.exe")
    return alias if os.path.lexists(alias) else (shutil.which("winget") or "")


def install_command(tool) -> list[str]:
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


def install_tool(tool, log, cancel=None) -> str:
    """Install the program with winget. Returns the explanation of the error, or ""."""
    if tool.folder == "TightVNC" and is_registered("TightVNC"):
        # Installing again with only the viewer would remove the server from those who use it.
        return ("it appears to be installed, but tvnviewer.exe cannot be found. Use "
                "\"Choose the file…\", or add the Viewer with TightVNC's installer.")
    # A child installer may keep stdout open after winget exits. Wait for the
    # actual process, never for EOF on an inherited pipe.
    with tempfile.TemporaryFile() as output:
        try:
            proc = subprocess.Popen(install_command(tool), stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, **POPEN)
        except OSError as exc:
            return f"winget could not be started ({exc})."
        for _ in range(1200):  # five minutes
            if cancel is not None and cancel.is_set():
                break
            try:
                proc.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                continue
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
            reason = "cancelled" if cancel is not None and cancel.is_set() else "timed out"
            return f"winget {reason}. Check any Windows installer still open and click Check again."
        code = proc.returncode & 0xFFFFFFFF
        output.seek(0)
        for raw in output:
            line = raw.decode("utf-8", "replace").split("\r")[-1].strip()
            if re.search(r"\w{2}", line) and not re.search(r"[█▒]", line):
                log(line)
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
