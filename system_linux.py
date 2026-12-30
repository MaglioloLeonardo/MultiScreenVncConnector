"""What the program asks of Linux. `system_windows.py` has the same functions for Windows.

Import it before creating any Tk window: see `_load_x11`. Only the standard library is used, plus
three C libraries reached with ctypes: libX11 (Tk already needs it), libXrandr and libsecret (both
can be missing).
"""
from __future__ import annotations

import contextlib
import ctypes
import fcntl
import functools
import lzma
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import tkinter as tk
import time
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_uint, c_ulong, c_void_p
from pathlib import Path
from tkinter import font as tkfont, messagebox

from drawing import draw_marks                  # noqa: F401  (part of what this module offers)

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "VncTunnelManager"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "VncTunnelManager"
EXE = ""
TOOLS = "linux/tools"                       # folder of the programs included
POPEN = {}                          # nothing special to start other programs
PIP = "python3 -m pip"
PASSWORD_KEPT = "It goes in the keyring of this desktop, if there is one"
WINDOW_CLASS = "Vnc-tunnel-manager"         # of all our windows, so that the desktop groups them
VIDEO_WINDOW_CLASS = WINDOW_CLASS


# ───────────────────────── Single file program ─────────────────────────
_bundle = {}                        # what another copy of this program needs back


def _leave_the_bundle() -> None:
    """PyInstaller points LD_LIBRARY_PATH at the libraries inside our file. plink, RustDesk and the
    browser would load those instead of the system's. Taking it away changes nothing for us: it was
    read when this process started."""
    if getattr(sys, "frozen", False):
        for name in ("LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG"):
            if name in os.environ:
                _bundle[name] = os.environ.pop(name)
        if "LD_LIBRARY_PATH_ORIG" in _bundle:           # the user's own, from before we started
            os.environ["LD_LIBRARY_PATH"] = _bundle["LD_LIBRARY_PATH_ORIG"]


_leave_the_bundle()


def own_copy() -> dict:
    """Extra arguments to start another copy of this program. It uses the folder this one has already
    unpacked, and without that variable it would not find the libraries there."""
    return {"env": {**os.environ, **_bundle}}


def _library(name: str, functions: dict) -> ctypes.CDLL:
    """Load a system library. OSError if it is missing.

    PyInstaller copies into the program the libraries whose names it reads inside a `CDLL("...")`.
    libsecret must stay out: it has to match the desktop it talks to. So the name is a variable.
    """
    library = ctypes.CDLL(name)
    for function, (result, *arguments) in functions.items():
        getattr(library, function).restype = result
        getattr(library, function).argtypes = arguments
    return library


# ───────────────────────── Ports and processes ─────────────────────────
_sockets: dict[str, str] = {}       # inode of a listening socket -> "/proc/PID/fd/N" that holds it


def listening_ports(ports=None) -> dict[int, int]:
    """TCP ports listening for IPv4 on this PC: port -> PID of the program, 0 if it belongs to
    another user. Finding the owner means looking at every open file of every process, so whoever
    calls this often should pass the only `ports` that matter."""
    found = {}
    for table in ("tcp", "tcp6"):
        try:
            with open(f"/proc/net/{table}", encoding="ascii") as lines:
                rows = [line.split(None, 10) for line in lines if " 0A " in line]
        except OSError:             # no IPv6
            continue
        for row in rows:
            address, _, port = row[1].partition(":")
            # A socket on "::" takes IPv4 too, and so does an IPv4 address written as IPv6. (Linux
            # does not say here if the program asked for IPv6 only: then the port looks taken.)
            if row[3] == "0A" and (table == "tcp" or not int(address, 16) or address[16:24] == "FFFF0000") \
                    and (ports is None or int(port, 16) in ports):
                found.setdefault(int(port, 16), (row[9], int(row[7])))
    mine = {inode for inode, user in found.values() if user == os.getuid() or os.getuid() == 0}
    owners = _socket_owners(mine)
    return {port: owners.get(inode, 0) for port, (inode, _) in found.items()}


def _socket_owners(inodes: set[str]) -> dict[str, int]:
    """PIDs of the processes that hold these sockets."""
    owners, missing = {}, set()
    for inode in inodes:
        place = _sockets.get(inode, "")
        if place and _link(place) == f"socket:[{inode}]":
            owners[inode] = int(place.split("/")[2])        # still where it was last time
        else:
            _sockets.pop(inode, None)
            missing.add(f"socket:[{inode}]")
    for pid in filter(str.isdigit, os.listdir("/proc") if missing else ()):
        try:
            files = os.listdir(f"/proc/{pid}/fd")
        except OSError:             # another user's, or just ended
            continue
        for file in files:
            link = _link(f"/proc/{pid}/fd/{file}")
            if link in missing:
                missing.remove(link)
                owners[link[8:-1]] = int(pid)
                _sockets[link[8:-1]] = f"/proc/{pid}/fd/{file}"
        if not missing:
            break
    return owners


def _link(path: str) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def process_path(pid: int) -> str:
    """Path of the program with that PID, or an empty string if it cannot be read. For a script it
    is the interpreter."""
    # The mark is there when the file was replaced, by an update for example, while it was running.
    path, mark = _link(f"/proc/{pid}/exe"), " (deleted)"
    return path[:-len(mark)] if path.endswith(mark) else path


def terminate_pid(pid: int) -> bool:
    if pid <= 1:        # 0 would be this program and all those started with it, -1 every process
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


class ChildJob:
    """Ties processes to this one: if this program dies, they die too.

    A small shell waits on a pipe that only this program holds open. However the program ends, the
    kernel closes the pipe, and the shell kills the processes it was told about. Not what they
    started themselves: closing the program must not close the browser RustDesk opened to sign in.
    """
    # The start time (field 22 of /proc/PID/stat) tells a process from a later one with the same PID.
    # The name of the program comes before it in brackets and may contain anything.
    WATCHER = """
while read -r pid start; do all="$all $pid:$start"; done
for one in $all; do
    read -r line < "/proc/${one%:*}/stat" || continue
    set -- ${line##*)}
    [ "${20}" = "${one#*:}" ] && kill -9 "${one%:*}"
done"""

    def __init__(self):
        self._lock = threading.Lock()
        self._watcher: subprocess.Popen | None = None
        self._added: dict[str, subprocess.Popen] = {}

    def add(self, proc: subprocess.Popen) -> None:
        try:
            with open(f"/proc/{proc.pid}/stat", encoding="utf-8", errors="replace") as file:
                start = file.read().rpartition(")")[2].split()[19]
        except OSError:
            return              # it has already ended
        with self._lock:
            self._added = {line: p for line, p in self._added.items() if p.returncode is None}
            line = f"{proc.pid} {start}\n"
            self._added[line] = proc
            if self._watcher and self._watcher.poll() is None and self._tell(line):
                return
            # The first time, or somebody killed it.
            try:
                self._watcher = subprocess.Popen(
                    ["/bin/sh", "-c", self.WATCHER], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, bufsize=0, cwd="/", start_new_session=True,
                    env={})     # inside the packaged program LD_LIBRARY_PATH is not for system programs
            except OSError:
                return          # the processes work all the same, they are only not tied to this one
            self._tell("".join(self._added))

    def close(self) -> None:
        """Reap the watcher once the command it guarded has finished."""
        with self._lock:
            if self._watcher is not None:
                self._watcher.stdin.close()
                self._watcher.wait()
                self._watcher = None
            self._added.clear()

    def _tell(self, lines: str) -> bool:
        try:
            self._watcher.stdin.write(lines.encode())
            return True
        except OSError:
            return False


_instances = []             # locks held until the program ends


def only_instance(title: str) -> bool:
    """False if the program is already open: then its window comes to the front."""
    if _lock_instance("vnc-tunnel-manager"):
        return True
    try:
        window = find_window(WINDOW_CLASS, title)
        if window:
            focus_window(window)
    except OSError:
        window = 0
    return not window


def _lock_instance(name: str) -> bool:
    """False if another copy of the program is already running for this user."""
    folder = Path(os.environ.get("XDG_RUNTIME_DIR") or CONFIG_DIR)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        lock = open(folder / f"{name}.lock", "a")
        os.fchmod(lock.fileno(), 0o1600)    # "sticky": what is not may be cleaned up in that folder
    except OSError:
        return True             # better two copies than none
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return False
    except OSError:
        pass
    _instances.append(lock)     # the kernel frees it when the program ends, in any way
    return True


# ───────────────────────── Passwords ─────────────────────────
class _GError(ctypes.Structure):
    _fields_ = [("domain", ctypes.c_uint32), ("code", c_int), ("message", c_char_p)]


class _NoPassword(OSError):
    pass


class _Keyring:
    """The keyring of the desktop (GNOME Keyring, KWallet...), which encrypts what it holds with the
    password of the Linux account. Every method raises OSError if it cannot do its job."""
    ANSWER = 5                  # seconds given to the keyring
    PERSON = 60                 # and to the user, when the desktop asks for the password to open it

    def __init__(self):
        self._gio = _library("libgio-2.0.so.0", {"g_cancellable_new": (c_void_p,),
                                                 "g_cancellable_cancel": (None, c_void_p)})
        self._gobject = _library("libgobject-2.0.so.0", {"g_object_unref": (None, c_void_p)})
        self._glib = _library("libglib-2.0.so.0", {"g_error_free": (None, c_void_p),
                                                   "g_list_append": (c_void_p, c_void_p, c_void_p)})
        error = POINTER(POINTER(_GError))
        # Those ending in "..." in C: only the fixed arguments are declared.
        self._secret = _library("libsecret-1.so.0", {
            "secret_schema_new": (c_void_p, c_char_p, c_int),
            "secret_service_get_sync": (c_void_p, c_int, c_void_p, error),
            "secret_collection_for_alias_sync": (c_void_p, c_void_p, c_char_p, c_int, c_void_p, error),
            "secret_collection_get_locked": (c_int, c_void_p),
            "secret_service_unlock_sync": (c_int, c_void_p, c_void_p, c_void_p, c_void_p, error),
            "secret_password_store_sync": (c_int, c_void_p, c_char_p, c_char_p, c_char_p, c_void_p, error),
            "secret_password_lookup_sync": (c_void_p, c_void_p, c_void_p, error),
            "secret_password_clear_sync": (c_int, c_void_p, c_void_p, error),
            "secret_password_free": (None, c_void_p)})
        self._schema = self._secret.secret_schema_new(b"VncTunnelManager", 0, b"user", 0, None)
        service = self._call(self.ANSWER, self._secret.secret_service_get_sync, 0)
        box = self._call(self.ANSWER, self._secret.secret_collection_for_alias_sync, service, b"default", 0)
        # It is closed when Linux signs the user in without asking the password. It must be opened
        # first: what is inside a closed one is not found, and the desktop would not even ask.
        if box and self._secret.secret_collection_get_locked(box) and not self._call(
                self.PERSON, self._secret.secret_service_unlock_sync, service,
                self._glib.g_list_append(None, box), result=(None,)):
            raise OSError("not opened")
        # Without any, the desktop makes one at the first password and asks how to protect it.
        self._store_time = self.ANSWER if box else self.PERSON

    def _call(self, seconds: float, function, *before, result=(), after=()):
        """Call a function of libsecret, giving up after some seconds. They all take, in the middle,
        a way to stop them and the place for an error."""
        cancel, error = self._gio.g_cancellable_new(), POINTER(_GError)()
        timer = threading.Timer(seconds, self._gio.g_cancellable_cancel, (cancel,))
        timer.daemon = True
        timer.start()
        try:
            answer = function(*before, cancel, *result, byref(error), *after)
        finally:
            timer.cancel()
            timer.join()
            self._gobject.g_object_unref(cancel)
        if error:
            message = error.contents.message.decode("utf-8", "replace")
            self._glib.g_error_free(error)
            raise OSError(message)
        return answer

    def store(self, user: str, text: str) -> None:
        if not self._call(self._store_time, self._secret.secret_password_store_sync, self._schema, b"default",
                          f"VNC Tunnel Manager: password of {user}".encode(), text.encode(),
                          after=(b"user", user.encode(), None)):
            raise OSError("not saved")

    def lookup(self, user: str) -> str:
        found = self._call(self.ANSWER, self._secret.secret_password_lookup_sync, self._schema,
                           after=(b"user", user.encode(), None))
        if not found:
            raise _NoPassword("no password there")
        try:
            return ctypes.string_at(found).decode()
        finally:
            self._secret.secret_password_free(found)

    def clear(self, user: str) -> None:
        self._call(self.ANSWER, self._secret.secret_password_clear_sync, self._schema,
                   after=(b"user", user.encode(), None))


_IN_KEYRING, _IN_FILE = "keyring", "plain:"
_passwords: dict[str, str] = {}         # those already read or written: the program asks at every turn
_passwords_lock = threading.Lock()
_keyring: _Keyring | None = None
_keyring_failed = False


def _with_keyring(method: str, *arguments):
    """Once it has not answered, or the user refused to open it, it is not asked again: every
    attempt could stop the program for seconds, or bring up the desktop's question again."""
    global _keyring, _keyring_failed
    if _keyring_failed:
        raise OSError("the keyring did not answer before")
    try:
        _keyring = _keyring or _Keyring()
        return getattr(_keyring, method)(*arguments)
    except _NoPassword:
        raise
    except (OSError, AttributeError) as exc:        # AttributeError: a libsecret too old
        _keyring_failed = True
        raise OSError(f"keyring: {exc}") from exc


def encrypt(user: str, text: str) -> str:
    """Put the password of a user in the desktop's keyring. Returns what to write in the settings:
    a mark or, where there is no keyring, the password itself. So that file must be readable by this
    account only."""
    with _passwords_lock:
        _passwords[user] = text
        try:
            _with_keyring("store", user, text)
            return _IN_KEYRING
        except OSError:
            return _IN_FILE + text


def decrypt(user: str, saved: str) -> str:
    """The password, from what `encrypt` returned. OSError if the keyring does not give it."""
    if saved.startswith(_IN_FILE):
        return saved[len(_IN_FILE):]
    if saved != _IN_KEYRING:
        raise ValueError("not written by this program")
    with _passwords_lock:
        if user not in _passwords:
            _passwords[user] = _with_keyring("lookup", user)
        return _passwords[user]


def forget(user: str, saved: str) -> None:
    """Delete a password that `encrypt` saved."""
    with _passwords_lock, contextlib.suppress(OSError):
        _passwords.pop(user, None)
        if saved == _IN_KEYRING:
            _with_keyring("clear", user)


# ───────────────────────── Windows ─────────────────────────
class _Attributes(ctypes.Structure):
    _fields_ = [("x", c_int), ("y", c_int), ("width", c_int), ("height", c_int), ("border", c_int),
                ("depth", c_int), ("visual", c_void_p), ("root", c_ulong), ("class_", c_int),
                ("bit_gravity", c_int), ("win_gravity", c_int), ("backing_store", c_int),
                ("backing_planes", c_ulong), ("backing_pixel", c_ulong), ("save_under", c_int),
                ("colormap", c_ulong), ("map_installed", c_int), ("map_state", c_int),
                ("all_events", c_long), ("our_events", c_long), ("not_propagated", c_long),
                ("override_redirect", c_int), ("screen", c_void_p)]


class _ClientMessage(ctypes.Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
                ("window", c_ulong), ("message_type", c_ulong), ("format", c_int), ("data", c_long * 5),
                ("rest_of_XEvent", c_long * 12)]


class _Monitor(ctypes.Structure):
    _fields_ = [("name", c_ulong), ("primary", c_int), ("automatic", c_int), ("outputs_number", c_int),
                ("x", c_int), ("y", c_int), ("width", c_int), ("height", c_int),
                ("width_mm", c_int), ("height_mm", c_int), ("outputs", c_void_p)]


def _load_x11() -> ctypes.CDLL | None:
    """libX11, the same copy Tk uses: the system gives a library already loaded under that name.

    A window can close while we ask about it, and Xlib's way of handling the error is to end the
    whole program. The handler is one for all the connections. When Tk installs its own it keeps the
    one it finds and gives it the errors it does not expect, ours included: so a harmless one must be
    there before Tk's. It is a C function, XConnectionNumber (it takes a connection and returns a
    number, nothing else), because Xlib could call a Python one while Python is closing down.
    """
    try:
        x11 = _library("libX11.so.6", {
            "XInitThreads": (c_int,), "XSetErrorHandler": (c_void_p, c_void_p),
            "XOpenDisplay": (c_void_p, c_char_p), "XDefaultRootWindow": (c_ulong, c_void_p),
            "XSync": (c_int, c_void_p, c_int), "XFree": (c_int, c_void_p),
            "XInternAtom": (c_ulong, c_void_p, c_char_p, c_int),
            "XQueryTree": (c_int, c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_ulong),
                           POINTER(POINTER(c_ulong)), POINTER(c_uint)),
            "XGetWindowProperty": (c_int, c_void_p, c_ulong, c_ulong, c_long, c_long, c_int, c_ulong,
                                   POINTER(c_ulong), POINTER(c_int), POINTER(c_ulong), POINTER(c_ulong),
                                   POINTER(c_void_p)),
            "XChangeProperty": (c_int, c_void_p, c_ulong, c_ulong, c_ulong, c_int, c_int, c_char_p, c_int),
            "XGetWindowAttributes": (c_int, c_void_p, c_ulong, POINTER(_Attributes)),
            "XTranslateCoordinates": (c_int, c_void_p, c_ulong, c_ulong, c_int, c_int, POINTER(c_int),
                                      POINTER(c_int), POINTER(c_ulong)),
            "XMapRaised": (c_int, c_void_p, c_ulong), "XWithdrawWindow": (c_int, c_void_p, c_ulong, c_int),
            "XDefaultScreen": (c_int, c_void_p),
            "XMoveResizeWindow": (c_int, c_void_p, c_ulong, c_int, c_int, c_uint, c_uint),
            "XSetInputFocus": (c_int, c_void_p, c_ulong, c_int, c_ulong),
            "XSendEvent": (c_int, c_void_p, c_ulong, c_int, c_long, POINTER(_ClientMessage))})
    except OSError:
        return None
    x11.XInitThreads()      # several threads use Xlib here. From version 1.8 it does this by itself
    x11.XSetErrorHandler(ctypes.cast(x11.XConnectionNumber, c_void_p))
    return x11


_x11 = _load_x11()
_x_lock = threading.RLock()
_display = None                     # our own connection, separate from Tk's
_atoms: dict[str, int] = {}


@contextlib.contextmanager
def _x():
    """Our connection to the screen, for one thread at a time. OSError without a graphical session."""
    global _display
    with _x_lock:
        if not _display:
            _display = _x11 and _x11.XOpenDisplay(None)
            if not _display:
                raise OSError("no graphical session")
        yield _display
        _x11.XSync(_display, True)      # what was asked reaches the screen now, and errors come back


def _atom(name: str) -> int:
    if name not in _atoms:
        _atoms[name] = _x11.XInternAtom(_display, name.encode(), False)
    return _atoms[name]


def _property(window: int, name: str):
    """A property of a window: bytes or a tuple of numbers. An empty tuple if there is none."""
    kind, size, count, rest, data = c_ulong(), c_int(), c_ulong(), c_ulong(), c_void_p()
    if _x11.XGetWindowProperty(_display, window, _atom(name), 0, 4096, False, 0, byref(kind), byref(size),
                               byref(count), byref(rest), byref(data)) or not data:
        return ()
    try:
        if size.value == 32:        # Xlib hands these out as C longs
            return tuple((c_ulong * count.value).from_address(data.value))
        return ctypes.string_at(data, count.value)
    finally:
        _x11.XFree(data)


def _attributes(window: int) -> _Attributes | None:
    found = _Attributes()
    return found if _x11.XGetWindowAttributes(_display, window, byref(found)) else None


def _windows() -> list[int]:
    """The windows of all programs. The window manager puts those on screen inside frames of its own,
    and lists them; the hidden ones hang directly from the root window."""
    root, unused = _x11.XDefaultRootWindow(_display), c_ulong()
    children, count = POINTER(c_ulong)(), c_uint()
    listed = list(_property(root, "_NET_CLIENT_LIST"))
    if _x11.XQueryTree(_display, root, byref(unused), byref(unused), byref(children), byref(count)) and children:
        listed += children[:count.value]
        _x11.XFree(children)
    return list(dict.fromkeys(listed))


def _described(window: int) -> tuple[int, str, str]:
    kind = _property(window, "WM_CLASS") or b""
    title = _property(window, "_NET_WM_NAME") or _property(window, "WM_NAME") or b""
    try:
        title = title.decode()
    except UnicodeDecodeError:
        title = title.decode("latin-1")
    # WM_CLASS holds two names: that of the instance and that of the class.
    return window, kind.decode("latin-1").rstrip("\0").rpartition("\0")[2], title


def _tell_manager(window: int, message: str, *data: int) -> bool:
    """Ask the window manager for something. False if it does not know how to do it."""
    root = _x11.XDefaultRootWindow(_display)
    if _atom(message) not in _property(root, "_NET_SUPPORTED"):
        return False
    CLIENT_MESSAGE, SUBSTRUCTURE_NOTIFY_AND_REDIRECT = 33, 0x180000
    event = _ClientMessage(type=CLIENT_MESSAGE, window=window, message_type=_atom(message), format=32)
    event.data[:] = [*data, *[0] * (5 - len(data))]
    _x11.XSendEvent(_display, root, False, SUBSTRUCTURE_NOTIFY_AND_REDIRECT, byref(event))
    return True


_owners: dict[int, int] = {}        # window -> PID written on it, or 0
_owners_until = 0.0


def windows_of(pid: int) -> list[tuple[int, str, str]]:
    """Windows of a process, hidden ones too: (window, class, title)."""
    global _owners, _owners_until
    with _x():
        # A desktop has hundreds of windows and this is called in a loop, so whose they are is
        # remembered. Only for a second: the number of a closed window can be given to another.
        now, known = time.monotonic(), _owners
        if now > _owners_until:
            known, _owners_until = {}, now + 1
        _owners = {window: known[window] if window in known else (*_property(window, "_NET_WM_PID"), 0)[0]
                   for window in _windows()}
        return [_described(window) for window, owner in _owners.items() if owner == pid]


def find_window(kind: str, title: str) -> int:
    """A window with that class and that title, hidden ones too. 0 if there is none."""
    with _x():
        return next((w for w in _windows() if _described(w)[1:] == (kind, title)), 0)


def is_visible(window: int) -> bool:
    """Is it on the screen? A minimised window counts as visible, a hidden one does not."""
    with _x():
        found = _attributes(window)
        if not found:
            return False
        state = _property(window, "WM_STATE")       # written by the window manager: 0 is hidden
        return bool(state[0] if state else found.map_state)


def hide_window(window: int) -> None:
    with _x() as display:
        _x11.XWithdrawWindow(display, window, _x11.XDefaultScreen(display))


def focus_window(window: int) -> None:
    """Bring a window to the front, also if it is minimised or hidden."""
    with _x() as display:
        if not is_visible(window):
            _x11.XMapRaised(display, window)
        # 2: asked by the user through a tool like a taskbar. Otherwise the window manager may only
        # make the window blink.
        if not _tell_manager(window, "_NET_ACTIVE_WINDOW", 2):
            _x11.XMapRaised(display, window)
            _x11.XSync(display, False)
            _x11.XSetInputFocus(display, window, 2, 0)


show_window = focus_window


def _on_screen(pid: int, kind: str = "") -> list[tuple[int, str]]:
    """The visible windows of a process, without menus and the like."""
    return [(window, found) for window, found, _ in windows_of(pid)
            if kind in ("", found) and is_visible(window)
            and not (_attributes(window) or _Attributes(override_redirect=1)).override_redirect]


def focus_window_of(pid: int) -> bool:
    """Bring the window of a process to the front. False if it does not have one yet."""
    with _x():
        for window, _ in _on_screen(pid):
            focus_window(window)
            return True
        return False


def set_window_title(window: int, title: str) -> None:
    text, REPLACE = title.encode(), 0
    with _x() as display:
        for name in ("_NET_WM_NAME", "WM_NAME"):
            _x11.XChangeProperty(display, window, _atom(name), _atom("UTF8_STRING"), 8, REPLACE,
                                 text, len(text))


# ── place ──
_MAXIMIZED = ("_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ")
_FULLSCREEN = ("_NET_WM_STATE_FULLSCREEN",)
_NORTH_WEST, _STATIC = 1, 10
_moved: set[tuple[int, int]] = set()      # windows already taken to another monitor


def _place(window: int) -> tuple | None:
    """(x, y, width, height, maximised, full screen). The place is that of the contents, without the
    frame: this way it does not depend on the frame, which may still be missing."""
    found, x, y, unused = _attributes(window), c_int(), c_int(), c_ulong()
    if not found or not _x11.XTranslateCoordinates(_display, window, found.root, 0, 0, byref(x), byref(y),
                                                   byref(unused)):
        return None
    state = _property(window, "_NET_WM_STATE")
    full = _atom(_FULLSCREEN[0]) in state
    return (x.value, y.value, found.width, found.height,
            not full and all(_atom(name) in state for name in _MAXIMIZED), full)


def _move(window: int, x: int, y: int, size: tuple = (), gravity: int = _STATIC) -> None:
    # "Static" gravity: x and y are those of the contents and not of the frame.
    given = 0b0011 if not size else 0b1111
    if _tell_manager(window, "_NET_MOVERESIZE_WINDOW", gravity | given << 8 | 2 << 12, x, y, *size):
        return
    now = _attributes(window)
    left, _, top, _ = _property(window, "_NET_FRAME_EXTENTS") or (0, 0, 0, 0)
    if now:         # to this request a window manager answers by placing the frame
        _x11.XMoveResizeWindow(_display, window, x - left, y - top, *(size or (now.width, now.height)))


def _set_state(window: int, on: bool, names: tuple) -> None:
    _tell_manager(window, "_NET_WM_STATE", int(on), *([*map(_atom, names), 0][:2]), 2)


def window_place(pid: int) -> tuple | None:
    """Class, position and size of the window of a process, to give them to another one later."""
    with _x():
        for window, kind in _on_screen(pid):
            place = _place(window)
            if place:
                return kind, place
        return None


def set_window_place(pid: int, kind: str, place: tuple) -> bool:
    """Move the window of a process there. False if it does not have that window yet. An empty `kind`
    is any class: the programs change it from one version to the next.

    It can be called again and again: what is already in place is not touched. Whether a window is
    full screen is up to the program that opens it, not to this.
    """
    x, y, width, height, maximized, full = place
    with _x():
        for window, _ in _on_screen(pid, kind):
            now = _place(window)
            if not now or now == tuple(place):
                return bool(now)
            if now[4:] == (maximized, full) != (False, False):
                # It only has to change monitor. Just once, or it would go on blinking: some programs
                # choose the monitor themselves and go back to theirs. A window becoming full screen
                # is left alone until it fills one.
                if now[:2] != (x, y) and (pid, window) not in _moved and (
                        maximized or {now[:4], (x, y, width, height)} <= {*_monitors()}):
                    _moved.add((pid, window))
                    state = _MAXIMIZED if maximized else _FULLSCREEN
                    _set_state(window, False, state)
                    _move(window, x, y, gravity=_NORTH_WEST)
                    _set_state(window, True, state)
                return True
            if now[5]:
                return True
            if now[4]:
                _set_state(window, False, _MAXIMIZED)
            if full:
                _move(window, x, y, gravity=_NORTH_WEST)
            elif maximized:         # first on the right monitor; the size to go back to stays its own
                _move(window, x, y)
                _set_state(window, True, _MAXIMIZED)
            else:
                _move(window, x, y, (width, height))
            return True
        return False


def _monitors() -> list[tuple[int, int, int, int]]:
    """Place and size of each monitor; the whole screen as one if the system does not say."""
    root, count = _x11.XDefaultRootWindow(_display), c_int()
    whole = _attributes(root)
    try:
        randr = _library("libXrandr.so.2", {
            "XRRGetMonitors": (POINTER(_Monitor), c_void_p, c_ulong, c_int, POINTER(c_int)),
            "XRRFreeMonitors": (None, c_void_p)})
        monitors = randr.XRRGetMonitors(_display, root, True, byref(count))
        if monitors and count.value > 0:
            areas = [(m.x, m.y, m.width, m.height) for m in monitors[:count.value]]
            randr.XRRFreeMonitors(monitors)
            return areas
    except (OSError, AttributeError):
        pass
    return [(0, 0, whole.width, whole.height)]


def on_a_monitor(x: int, y: int, width: int, height: int) -> bool:
    """Is at least a part of this rectangle on a monitor?"""
    with _x():
        return any(x < left + w and left < x + width and y < top + h and top < y + height
                   for left, top, w, h in _monitors())


# ───────────────────────── Questions without a window ─────────────────────────
def _sign(window: int) -> None:
    """Write our PID on a Tk window, so that `focus_window_of` finds it: Tk does not do it."""
    with _x() as display:
        unused, outer, children, count = c_ulong(), c_ulong(), POINTER(c_ulong)(), c_uint()
        # What the window manager sees is the window Tk puts around its own.
        if _x11.XQueryTree(display, window, byref(unused), byref(outer), byref(children), byref(count)):
            _x11.XFree(children)
            _x11.XChangeProperty(display, outer, _atom("_NET_WM_PID"), _atom("CARDINAL"), 32, 0,
                                 bytes(c_ulong(os.getpid())), 1)


def _message(kind: str, title: str, text: str):
    try:
        root = tk.Tk()
    except tk.TclError:                 # no graphical session
        print(f"{title}: {text}", file=sys.stderr)
        return None
    root.withdraw()

    def in_front():
        call = root.tk.call
        for box in root.tk.splitlist(call("winfo", "children", ".")):
            call("wm", "attributes", box, "-topmost", True)
            call("focus", "-force", call("focus", "-lastfor", box))
            _sign(int(call("winfo", "id", box), 16))

    try:
        root.after(100, in_front)       # by then the box is there
        return getattr(messagebox, kind)(title, text, parent=root)
    finally:
        root.destroy()


def ask(title: str, text: str) -> bool:
    """A yes or no question, for a process without a Tk window."""
    return bool(_message("askyesno", title, text))


def show_error(title: str, text: str) -> None:
    _message("showerror", title, text)


# ───────────────────────── RustDesk ─────────────────────────
RUSTDESK_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "rustdesk"
RUSTDESK_CONFIG = "."                       # where its settings are in that folder
RUSTDESK_LOGS = Path.home() / ".local/share/logs/RustDesk"         # it ignores XDG_DATA_HOME here
RUSTDESK_ARCHIVE = "rustdesk-{}-x86_64.deb"
RUSTDESK_INSTALLED = "/usr/share/rustdesk/rustdesk"
RUSTDESK_ENV = {
    # With a session bus it would hand the request over to the RustDesk the user may have open, and
    # end: we could neither hide that one nor close it. The variable cannot be just missing, or a new
    # bus would be started and left behind.
    "DBUS_SESSION_BUS_ADDRESS": "disabled:",
    "GDK_BACKEND": "x11",                   # in a Wayland session nobody could hide its windows
    "DISABLE_RUSTDESK_RESTORE_WINDOW_POSITION": "1"}
RUSTDESK_HANDS_OVER = False                 # see above
# To sign in it takes a copy that only shows the main window. Without --no-server it would also let
# others control this PC.
RUSTDESK_SIGN_IN = ("--no-server",)
RUSTDESK_MAIN, RUSTDESK_TUNNEL = "main", "tunnel"       # they have the same class: the title tells them apart


def rustdesk_windows(pid: int) -> list[tuple[int, str, str]]:
    """Its windows, hidden ones too: (window, RUSTDESK_MAIN or RUSTDESK_TUNNEL, title)."""
    with _x():
        return [(window, RUSTDESK_MAIN if title == "RustDesk" else RUSTDESK_TUNNEL, title)
                for window, _, title in windows_of(pid)
                if _property(window, "_NET_WM_WINDOW_TYPE")]            # GTK's service windows have none


def rustdesk_complete(archive: Path, folder: Path) -> bool:
    """`unpack_rustdesk` works in a folder that gets its name only at the end: it is all there or not at all."""
    return True


def unpack_rustdesk(archive: Path, folder: Path) -> None:
    """Take RustDesk's files out of its official .deb package, without installing it.

    A .deb is an "ar" archive: 8 bytes, then for each file a 60 byte header and its contents."""
    try:
        _unpack_deb(archive, folder)
    except (lzma.LZMAError, tarfile.TarError, EOFError, ValueError) as exc:
        raise OSError(exc) from exc


def _unpack_deb(archive: Path, folder: Path) -> None:
    with open(archive, "rb") as file:
        file.seek(8)
        while header := file.read(60):
            size = int(header[48:58])
            if header.startswith(b"data.tar.xz"):
                break
            file.seek(size + size % 2, os.SEEK_CUR)
        else:
            raise OSError("not the package we expected")
        root = "./usr/share/rustdesk/"
        with lzma.open(file) as data, tarfile.open(fileobj=data, mode="r|") as tar:
            for entry in tar:
                if entry.isfile() and entry.name.startswith(root) and ".." not in entry.name:
                    path = folder / entry.name[len(root):]
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with open(path, "wb") as out:
                        shutil.copyfileobj(tar.extractfile(entry), out)
                    path.chmod(entry.mode & 0o755)


# ───────────────────────── Programs ─────────────────────────
PROGRAM_FILES = []
INSTALL_BY_HAND = ("Install it with the package manager of this system (plink is in the package putty-tools) "
                   "or from the official site")


def winget_path() -> str:
    """Only Windows has it."""
    return ""


def tool_places(tool) -> list[str]:
    """Where the program may be, whether or not it is there."""
    return [os.path.join(folder, tool.exe) for folder in os.environ.get("PATH", "").split(os.pathsep) if folder]


@functools.lru_cache
def file_version(path: str) -> tuple[int, ...]:
    """Version of plink, such as (0, 85). Empty if it does not say."""
    try:
        said = subprocess.run([path, "-V"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ()
    found = re.search(r"Release (\d+)\.(\d+)", said)
    return tuple(map(int, found.groups())) if found else ()


def prepare_putty_session(name: str, keepalive: int) -> bool:
    """Create the PuTTY session that makes plink check the line regularly. On Linux a session is a
    file. It goes in a folder of our own: the user's PuTTY settings are neither read nor written.

    Without those messages plink does not notice a dead line (Wi-Fi gone, PC back from sleep) and
    the tunnel looks open forever.
    """
    folder = CONFIG_DIR / "putty"
    # Without TryAgent=0 plink would first offer every key of the desktop's SSH agent, and the
    # server could refuse the login ("too many authentication failures") before the password.
    text = f"PingInterval=0\nPingIntervalSecs={keepalive}\nTryAgent=0\n"
    session = folder / "sessions" / name
    try:
        if not session.is_file() or session.read_text() != text:
            session.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle, path = tempfile.mkstemp(dir=folder)     # replaced in one go: another plink may be reading it
            with os.fdopen(handle, "w") as stream:
                stream.write(text)
            os.replace(path, session)
    except OSError:
        return False
    # The user's variables that would move part of the settings elsewhere, or change the protocol.
    for unwanted in ("PUTTYSESSIONS", "PUTTYSSHHOSTKEYS", "PUTTYSSHHOSTCAS", "PUTTYRANDOMSEED", "PLINK_PROTOCOL"):
        os.environ.pop(unwanted, None)
    os.environ["PUTTYDIR"] = str(folder)
    return True


# ───────────────────────── Look ─────────────────────────
def screen_dpi() -> float:
    """Dots per inch the desktop asks programs to use, 0 if it says nothing.

    Desktops put the scaling chosen by the user in the X resource Xft.dpi (96 = 100 %). Text given in
    points follows it by itself; winfo_fpixels, and so px(), does not: it goes by the millimetres the
    X server makes up, and the text would grow inside buttons and margins that stay small.
    """
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.restype = x11.XGetDefault.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XGetDefault.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        display = x11.XOpenDisplay(None)
        if not display:
            return 0
        value = x11.XGetDefault(display, b"Xft", b"dpi")
        dpi = float(ctypes.string_at(value)) if value else 0
        x11.XCloseDisplay(display)      # `value` belongs to the display: it goes with it
        return dpi if 48 <= dpi <= 480 else 0
    except (OSError, AttributeError, ValueError):
        return 0


def prepare_process(video: bool) -> None:
    """To be called before a process of ours opens its first window."""
    if video:           # nobody could move the window from outside in a Wayland session
        os.environ["SDL_VIDEODRIVER"] = "x11"
        os.environ["SDL_VIDEO_X11_WMCLASS"] = WINDOW_CLASS


def set_scaling(root: tk.Misc) -> None:
    """Make our measures in pixels agree with the size of the text. To be called right after tk.Tk()."""
    dpi = screen_dpi()
    if dpi:
        root.tk.call("tk", "scaling", dpi / 72)


# The first of these that is there. Tk asks for the "medium" weight: families that have one, such as
# Ubuntu, come out heavier than in the other programs, so those without it go first.
UI_FONTS = ("Cantarell", "Noto Sans", "Ubuntu", "DejaVu Sans")
LOG_FONTS = ("DejaVu Sans Mono", "Adwaita Mono", "Liberation Mono")


def _pick_font(root: tk.Misc, wanted: tuple[str, ...], otherwise: str) -> str:
    present = set(tkfont.families(root))
    return next((name for name in wanted if name in present), otherwise)


def _tune_toolkit(root: tk.Misc, colors: dict, ui_font: str, log_font: str) -> None:
    """What ttk styles do not reach: menus, message boxes and the other ready made dialogs. Windows
    draws them itself; here Tk does, grey and in relief like thirty years ago."""
    for name in tkfont.names(root):
        if name.startswith("Tk"):
            tkfont.nametofont(name).configure(family=log_font if name == "TkFixedFont" else ui_font)
    tkfont.nametofont("TkCaptionFont").configure(size=10, weight="normal")      # the text of message boxes
    root.tk_setPalette(background=colors["bg"], foreground=colors["text"], activeBackground=colors["hover"],
                       activeForeground=colors["text"], selectColor=colors["accent"],
                       selectBackground=colors["accent"], selectForeground=colors["on_accent"],
                       highlightBackground=colors["bg"], highlightColor=colors["accent"],
                       insertBackground=colors["text"])
    for option, value in {"background": colors["card"], "relief": "solid", "borderWidth": 1,
                          "activeBorderWidth": 4, "activeRelief": "flat"}.items():
        root.option_add(f"*Menu.{option}", value)
    root.option_add("*Entry.background", colors["field"])


_family = {"text": "TkDefaultFont", "fixed": "TkFixedFont"}


def font(size: int, bold: bool = False, fixed: bool = False) -> tuple:
    return _family["fixed" if fixed else "text"], size, "bold" if bold else "normal"


def prepare_look(root: tk.Misc, colors: dict) -> None:
    """Scaling, fonts, and the windows ttk styles do not reach."""
    set_scaling(root)
    _family.update(text=_pick_font(root, UI_FONTS, "DejaVu Sans"), fixed=_pick_font(root, LOG_FONTS, "monospace"))
    _tune_toolkit(root, colors, _family["text"], _family["fixed"])
