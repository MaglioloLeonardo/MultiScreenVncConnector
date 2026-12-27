"""What the tests do from outside, as the user or the system would, on Windows and on Linux.

On Linux it takes xdotool and ImageMagick.
"""
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
WINDOWS = sys.platform == "win32"
if WINDOWS:
    import winreg

    import system_windows as system
else:
    import system_linux as system


def shown(pid):
    """The windows of a process that are on the screen: (window, class, title)."""
    return [w for w in system.windows_of(pid) if system.is_visible(w[0])]


def moved(place, dx):
    """The place of a window, that many pixels to the right."""
    if WINDOWS:
        place.normal.left, place.normal.right = place.normal.left + dx, place.normal.right + dx
        return place
    return (place[0] + dx, *place[1:])


def corner(place):
    return (place.normal.left, place.normal.top) if WINDOWS else place[:2]


def run(*command):
    return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=10).stdout


def listening(pid):
    """Addresses on which a process accepts connections, such as "127.0.0.1:46001"."""
    if WINDOWS:
        lines = run(r"C:\Windows\System32\netstat.exe", "-ano", "-p", "TCP").splitlines()
        return [line.split()[1] for line in lines if line.split()[-1:] == [str(pid)] and "0.0.0.0:0" in line]
    return [line.split()[3] for line in run("ss", "-Hltnp").splitlines() if f"pid={pid}," in line]


def forget_putty_session(name):
    if WINDOWS:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"{system.PUTTY_SESSIONS}\{name}")
        except OSError:
            pass
    else:
        (system.CONFIG_DIR / "putty/sessions" / name).unlink(missing_ok=True)


if WINDOWS:
    WM_CLOSE, WM_KEYDOWN, WM_KEYUP, WM_MOUSEMOVE, WM_COMMAND, IDYES = 0x10, 0x100, 0x101, 0x200, 0x0111, 6
    _user, _pointer, _handle = system._user32, system.ctypes.c_void_p, system.wintypes.HWND

    def _post(window, message, wparam=0, lparam=0):
        _user.PostMessageW(_handle(window), message, _pointer(wparam), _pointer(lparam))

    def close(window):
        _post(window, WM_CLOSE)

    def press_f1(window):
        _post(window, WM_KEYDOWN, 0x70, 0x003B0001)
        _post(window, WM_KEYUP, 0x70, 0xC03B0001)

    def move_mouse(window, x, y):
        _post(window, WM_MOUSEMOVE, 0, y << 16 | x)

    def pixel(window, x, y):
        gdi = system.ctypes.windll.gdi32
        _user.GetDC.restype = _pointer
        dc = _user.GetDC(_handle(window))
        value = gdi.GetPixel(_pointer(dc), x, y)
        _user.ReleaseDC(_handle(window), _pointer(dc))
        return value & 255, value >> 8 & 255, value >> 16 & 255

    def question(pid):
        """The text of the question a process is asking, empty if there is none."""
        box = next((h for h, kind, _ in shown(pid) if kind == "#32770"), None)
        texts = []

        @system._WNDENUMPROC
        def visit(hwnd, _):
            text = system.ctypes.create_unicode_buffer(1024)
            _user.GetWindowTextW(hwnd, text, 1024)
            texts.append(text.value)
            return True
        if box:
            _user.EnumChildWindows(_handle(box), visit, 0)
        return "\n".join(texts)

    def answer_yes(pid):
        _post(next(h for h, kind, _ in shown(pid) if kind == "#32770"), WM_COMMAND, IDYES)
else:
    def close(window):
        with system._x():
            system._tell_manager(window, "_NET_CLOSE_WINDOW", 0, 2)

    def press_f1(window):
        run("xdotool", "windowactivate", "--sync", str(window), "key", "F1")

    def move_mouse(window, x, y):
        run("xdotool", "mousemove", "--window", str(window), str(x), str(y))

    def pixel(window, x, y):
        text = run("import", "-silent", "-window", str(window), "-crop", f"1x1+{x}+{y}", "-depth", "8", "txt:-")
        return tuple(bytes.fromhex(re.search(r"#([0-9A-F]{6})", text).group(1)))

    # The text of Tk's message box cannot be read from another process: the one with the video passes it
    # through a file (see `ask_through_a_file`).
    def _box(pid):
        return Path(f"/tmp/vtm-question-{pid}")

    def question(pid):
        try:
            return _box(pid).read_text(encoding="utf-8")
        except OSError:
            return ""

    def answer_yes(pid):
        _box(pid).unlink()

    def ask_through_a_file(title, text):
        import os
        box = _box(os.getpid())
        fresh = box.with_suffix(".new")
        fresh.write_text(text, encoding="utf-8")
        fresh.rename(box)
        while box.exists():
            time.sleep(0.02)
        return True


def main_video(app, options):
    """What the program does with --video, in the process of the tests."""
    if not WINDOWS:
        system.ask = ask_through_a_file
    return app.run_video(options)


assert WINDOWS or shutil.which("xdotool") and shutil.which("import"), "xdotool and ImageMagick are needed"
