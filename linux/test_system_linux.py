"""Tests of system_linux.py, with real processes and windows on a virtual screen of their own:

    python3 linux/test_system_linux.py

They need Xvfb, openbox and python3-tk. What else is missing (xdotool, gnome-keyring, sudo without a
password) only skips its own tests.
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, HERE)
import system_linux as system       # noqa: E402  before Tk, as in the program

session = []        # processes of the virtual screen
running = []        # those a test started


def setUpModule():
    os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp()
    os.environ["PYTHONPATH"] = HERE
    screen = subprocess.Popen(["Xvfb", "-displayfd", "1", "-noreset", "-screen", "0", "1600x900x24"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    os.environ["DISPLAY"] = ":" + screen.stdout.readline().strip()
    session.append(screen)
    set_monitors()
    session.append(subprocess.Popen(["openbox"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    root = system._x11.XDefaultRootWindow
    with system._x() as display:
        wait(lambda: system._property(root(display), "_NET_SUPPORTED"))


MONITORS = [(0, 0, 1000, 900), (1000, 0, 600, 600)]     # nothing under the second one


def set_monitors():
    """Split the virtual screen in two monitors."""
    pointer = system.POINTER(system._Monitor)
    randr = system._library("libXrandr.so.2", {
        "XRRGetMonitors": (pointer, system.c_void_p, system.c_ulong, system.c_int, system.POINTER(system.c_int)),
        "XRRAllocateMonitor": (pointer, system.c_void_p, system.c_int),
        "XRRSetMonitor": (None, system.c_void_p, system.c_ulong, pointer)})
    with system._x() as display:
        root = system._x11.XDefaultRootWindow(display)
        whole = randr.XRRGetMonitors(display, root, True, system.byref(system.c_int()))
        for number, area in enumerate(MONITORS):
            # The first takes the only output there is, or a monitor as large as the screen remains.
            monitor = randr.XRRAllocateMonitor(display, int(number == 0))
            if number == 0:
                system.c_ulong.from_address(monitor[0].outputs).value = \
                    system.c_ulong.from_address(whole[0].outputs).value
            monitor[0].name = system._atom(f"monitor{number}")
            monitor[0].x, monitor[0].y, monitor[0].width, monitor[0].height = area
            randr.XRRSetMonitor(display, root, monitor)


def tearDownModule():
    # Our own connection to the screen first: Xlib ends the program when it breaks.
    system._x11.XCloseDisplay.argtypes = (system.c_void_p,)
    system._x11.XCloseDisplay(system._display)
    system._display = None
    for proc in reversed(session):
        proc.kill()
        proc.wait()


def wait(condition, seconds: float = 5):
    """Wait for something to become true, and return it."""
    end = time.monotonic() + seconds
    while True:
        result = condition()
        if result or time.monotonic() > end:
            return result
        time.sleep(0.02)


def python(code: str, *arguments, **options) -> subprocess.Popen:
    """Run some Python in another process, and wait for its first line."""
    proc = subprocess.Popen([sys.executable, "-c", code, *map(str, arguments)], stdout=subprocess.PIPE,
                            text=True, **options)
    running.append(proc)
    proc.first_line = proc.stdout.readline().strip()
    return proc


def alive(pid: int) -> bool:
    """Is it still running? One that ended and nobody has collected does not count."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


class Case(unittest.TestCase):
    def tearDown(self):
        while running:
            proc = running.pop()
            proc.kill()
            proc.communicate()


LISTEN = """
import socket, sys, time
family, address, port = sys.argv[1:]
server = socket.socket(getattr(socket, family))
if family == "AF_INET6":
    server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind((address, int(port)))
server.listen()
print(server.getsockname()[1], flush=True)
time.sleep(60)
"""


class Ports(Case):
    def test_owner(self):
        for family, address, taken in (("AF_INET", "127.0.0.1", True), ("AF_INET", "0.0.0.0", True),
                                       ("AF_INET6", "::", True), ("AF_INET6", "::ffff:127.0.0.1", True),
                                       ("AF_INET6", "::1", False)):
            with self.subTest(address):
                proc = python(LISTEN, family, address, 0)
                port = int(proc.first_line)
                self.assertEqual(system.listening_ports().get(port), proc.pid if taken else None)

    def test_only_the_ports_asked_for(self):
        ports = [int(python(LISTEN, "AF_INET", "127.0.0.1", 0).first_line) for _ in range(2)]
        self.assertEqual(system.listening_ports(ports[:1]), {ports[0]: running[0].pid})

    def test_a_connection_is_not_a_listener(self):
        port = int(python(LISTEN, "AF_INET", "127.0.0.1", 0).first_line)
        with socket.create_connection(("127.0.0.1", port)) as client:
            self.assertNotIn(client.getsockname()[1], system.listening_ports())

    def test_the_owner_changes(self):
        first = python(LISTEN, "AF_INET", "127.0.0.1", 0)
        port = int(first.first_line)
        self.assertEqual(system.listening_ports((port,)), {port: first.pid})
        first.kill()
        first.wait()
        self.assertEqual(system.listening_ports((port,)), {})
        second = python(LISTEN, "AF_INET", "127.0.0.1", port)
        self.assertEqual(system.listening_ports((port,)), {port: second.pid})

    @unittest.skipIf(subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode
                     if shutil.which("sudo") else True, "no sudo")
    def test_another_user(self):
        proc = subprocess.Popen(["sudo", "-n", sys.executable, "-c", LISTEN, "AF_INET", "127.0.0.1", "0"],
                                stdout=subprocess.PIPE, text=True)
        port = int(proc.stdout.readline())
        self.assertEqual(system.listening_ports((port,)), {port: 0})
        subprocess.run(["sudo", "-n", "pkill", "-P", str(proc.pid)])
        subprocess.run(["sudo", "-n", "kill", str(proc.pid)])
        proc.communicate()


class Processes(Case):
    def test_path(self):
        with tempfile.TemporaryDirectory() as folder:
            program = shutil.copy(shutil.which("sleep"), f"{folder}/a program")
            proc = subprocess.Popen([program, "60"])
            running.append(proc)
            wait(lambda: system.process_path(proc.pid) == program)
            self.assertEqual(system.process_path(proc.pid), program)
            os.unlink(program)
            self.assertEqual(system.process_path(proc.pid), program)
        self.assertEqual(system.process_path(os.getpid()), os.path.realpath(sys.executable))
        self.assertEqual(system.process_path(0), "")

    def test_terminate(self):
        proc = subprocess.Popen(["sleep", "60"])
        running.append(proc)
        self.assertTrue(system.terminate_pid(proc.pid))
        self.assertEqual(proc.wait(5), -signal.SIGTERM)
        self.assertFalse(system.terminate_pid(proc.pid))
        with mock.patch.object(os, "kill") as kill:     # for real it would end this program, or everything
            for pid in (0, -1, 1):
                self.assertFalse(system.terminate_pid(pid))
            kill.assert_not_called()

    def test_only_instance(self):
        code = "import system_linux, time; print(system_linux._lock_instance('test'), flush=True); time.sleep(60)"
        first = python(code)
        self.assertEqual((first.first_line, python(code).first_line), ("True", "False"))
        first.kill()
        first.wait()
        self.assertEqual(python(code).first_line, "True")


class Job(Case):
    # Each process is started by a thread that ends at once, as the tunnels are.
    PROGRAM = """
import subprocess, system_linux, threading, time
job, pids = system_linux.ChildJob(), []
def start(*command):
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    job.add(proc)
    pids.append(proc.pid)
    if command[0] == "sh":
        pids.append(int(proc.stdout.readline()))
for command in (["sleep", "60"], ["sh", "-c", "setsid sleep 50 >/dev/null & echo $!; exec sleep 60"]):
    thread = threading.Thread(target=start, args=command)
    thread.start()
    thread.join()
print(*pids, job._watcher.pid, flush=True)
time.sleep(60)
"""

    def test_killed_program(self):
        proc = python(self.PROGRAM)
        first, second, grandchild, watcher = map(int, proc.first_line.split())
        self.addCleanup(lambda: alive(grandchild) and os.kill(grandchild, signal.SIGKILL))
        time.sleep(0.3)
        self.assertTrue(all(map(alive, (first, second, grandchild, watcher))))
        self.assertEqual(len(os.listdir(f"/proc/{watcher}/fd")), 3)         # nothing inherited
        proc.kill()
        self.assertTrue(wait(lambda: not any(map(alive, (first, second, watcher)))))
        self.assertTrue(alive(grandchild))

    def test_same_pid_but_another_process(self):
        mine, others = (subprocess.Popen(["sleep", "60"]) for _ in range(2))
        running.extend((mine, others))
        job = system.ChildJob()
        job.add(mine)
        job._tell(f"{others.pid} 12345\n")          # a process that has since ended had this PID
        job._watcher.stdin.close()
        self.assertTrue(wait(lambda: not alive(mine.pid)))
        job._watcher.wait(5)
        self.assertTrue(alive(others.pid))

    def test_somebody_kills_the_watcher(self):
        first, second = (subprocess.Popen(["sleep", "60"]) for _ in range(2))
        running.extend((first, second))
        job = system.ChildJob()
        job.add(first)
        job._watcher.kill()
        job._watcher.wait()
        job.add(second)
        job._watcher.stdin.close()
        self.assertTrue(wait(lambda: not alive(first.pid) and not alive(second.pid)))


class Passwords(Case):
    CODE = """
import sys, system_linux as system
system._Keyring.ANSWER = 1
print("ready", flush=True)
"""
    WRITE = CODE + 'saved = system.encrypt("anna", "pàss wörd €"); print(saved, system.decrypt("anna", saved))'
    READ = CODE + """
try:
    print(system.decrypt("anna", "keyring"))
except OSError as error:
    print("OSError", error)
"""
    STOP = 'import os, signal; os.kill(int(os.environ["DAEMON"]), signal.SIGSTOP)'
    FORGET = CODE + 'system.forget("anna", "keyring")'

    def setUp(self):
        if not (shutil.which("gnome-keyring-daemon") and shutil.which("dbus-run-session")):
            self.skipTest("no gnome-keyring")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = folder.name

    def run_in_session(self, keyring: str, *steps: str) -> list[str]:
        """Start a keyring in a D-Bus session of its own, then run the steps there."""
        script = "\n".join([keyring, "export DAEMON=$!", "sleep 1",
                            *(f'"{sys.executable}" -c "$STEP{i}"' for i in range(len(steps))), "kill -9 $DAEMON"])
        env = {**os.environ, "XDG_DATA_HOME": self.home, **{f"STEP{i}": step for i, step in enumerate(steps)}}
        env.pop("DISPLAY")          # nobody can answer a question of the desktop
        out = subprocess.run(["dbus-run-session", "--", "sh", "-c", script], env=env, text=True, timeout=30,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        return [part.strip() for part in out.split("ready\n")[1:]]

    DAEMON = "gnome-keyring-daemon --foreground --components=secrets"
    OPEN = f"printf secret | {DAEMON} --unlock >/dev/null &"
    CLOSED = f"{DAEMON} --start >/dev/null &"

    def test_open_keyring(self):
        self.assertEqual(self.run_in_session(self.OPEN, self.WRITE, self.READ, self.FORGET, self.READ),
                         ["keyring pàss wörd €", "pàss wörd €", "", "OSError no password there"])

    def test_closed_keyring(self):
        in_the_file = "plain:pàss wörd € pàss wörd €"
        self.assertEqual(self.run_in_session(self.CLOSED, self.WRITE), [in_the_file])   # there was none
        self.assertEqual(self.run_in_session(self.OPEN, self.WRITE), ["keyring pàss wörd €"])
        self.assertEqual(self.run_in_session(self.CLOSED, self.READ, self.WRITE),
                         ["OSError keyring: not opened", in_the_file])

    def test_keyring_that_does_not_answer(self):
        started = time.monotonic()
        self.assertEqual(self.run_in_session(self.OPEN, self.STOP, self.WRITE),
                         ["plain:pàss wörd € pàss wörd €"])
        self.assertLess(time.monotonic() - started, 5)

    def test_no_keyring(self):
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}), \
                mock.patch.multiple(system, _keyring=None, _keyring_failed=False):
            saved = system.encrypt("anna", "secret: one")
            self.assertEqual((saved, system.decrypt("anna", saved)), ("plain:secret: one", "secret: one"))
            with self.assertRaises(OSError):
                system.decrypt("bruno", "keyring")
            system.forget("bruno", "keyring")
        with self.assertRaises(ValueError):
            system.decrypt("anna", "AQAAANCMnd8")       # what Windows writes

    def test_no_libsecret(self):
        library = system._library

        def without(name, functions):
            if "secret" in name:
                raise OSError(f"{name}: cannot open shared object file")
            return library(name, functions)

        with mock.patch.multiple(system, _library=without, _keyring=None, _keyring_failed=False):
            self.assertEqual(system.encrypt("anna", "x"), "plain:x")


WINDOW = """
import system_linux as system, sys, tkinter as tk
root = tk.Tk(className="Finestra")
root.title("Prova è")
root.geometry(sys.argv[1])
root.update()
system._sign(root.winfo_id())       # Tk does not write the PID of the program on its windows
print("ready", flush=True)
root.mainloop()
"""


class Windows(Case):
    def open(self, geometry: str = "400x300+200+150") -> tuple[int, int]:
        pid = python(WINDOW, geometry).pid
        self.assertTrue(wait(lambda: system.window_place(pid)))
        return pid, system.windows_of(pid)[0][0]

    @staticmethod
    def active() -> int:
        with system._x() as display:
            return (*system._property(system._x11.XDefaultRootWindow(display), "_NET_ACTIVE_WINDOW"), 0)[0]

    def test_found(self):
        pid, window = self.open()
        self.assertEqual(system.windows_of(pid), [(window, "Finestra", "Prova è")])
        self.assertEqual(system.find_window("Finestra", "Prova è"), window)
        self.assertEqual(system.find_window("Finestra", "Prova"), 0)
        self.assertEqual(system.windows_of(os.getpid()), [])

    def test_title(self):
        pid, window = self.open()
        system.set_window_title(window, "RustDesk (è €)")
        self.assertEqual(system.windows_of(pid)[0][2], "RustDesk (è €)")

    def test_hide_and_show(self):
        pid, window = self.open()
        self.assertTrue(system.is_visible(window))
        system.hide_window(window)
        self.assertTrue(wait(lambda: not system.is_visible(window)))
        self.assertEqual([found[0] for found in system.windows_of(pid)], [window])
        self.assertIsNone(system.window_place(pid))
        self.assertFalse(system.focus_window_of(pid))
        system.show_window(window)
        self.assertTrue(wait(lambda: system.is_visible(window)))

    def test_focus(self):
        first, window = self.open()
        second, other = self.open("300x200+250+200")
        self.assertTrue(system.focus_window_of(first))
        self.assertTrue(wait(lambda: self.active() == window))
        with system._x() as display:
            system._x11.XIconifyWindow.argtypes = (system.c_void_p, system.c_ulong, system.c_int)
            system._x11.XIconifyWindow(display, other, 0)
        self.assertTrue(wait(lambda: system._property(other, "WM_STATE")[:1] == (3,)))
        self.assertTrue(system.is_visible(other))       # minimised is not hidden
        system.focus_window(other)
        self.assertTrue(wait(lambda: self.active() == other and system._attributes(other).map_state))
        system.hide_window(window)
        self.assertTrue(wait(lambda: not system.is_visible(window)))
        system.focus_window(window)
        self.assertTrue(wait(lambda: self.active() == window))

    def test_place(self):
        """The place of a window is given to the next one, and then nothing moves any more."""
        for maximized in (False, True):
            with self.subTest(maximized=maximized):
                pid, window = self.open("640x400+330+210")
                if maximized:
                    with system._x():
                        system._set_state(window, True, system._MAXIMIZED)
                    self.assertTrue(wait(lambda: system.window_place(pid)[1][4]))
                time.sleep(0.2)
                kind, place = system.window_place(pid)
                self.assertEqual(place[4:], (maximized, False))
                pid, _ = self.open("300x200+0+0")
                self.assertNotEqual(system.window_place(pid)[1], place)
                self.assertFalse(system.set_window_place(pid, "Another", place))
                for _ in range(5):
                    self.assertTrue(system.set_window_place(pid, kind, place))
                    time.sleep(0.05)
                    self.assertEqual(system.window_place(pid), (kind, place))
        self.assertFalse(system.set_window_place(os.getpid(), kind, place))

    def test_monitors(self):
        self.assertTrue(system.on_a_monitor(1500, 500, 200, 200))
        self.assertTrue(system.on_a_monitor(-10, -10, 11, 11))
        self.assertTrue(system.on_a_monitor(900, 700, 200, 24))
        self.assertFalse(system.on_a_monitor(1000, 600, 200, 24))
        self.assertFalse(system.on_a_monitor(1600, 0, 200, 200))
        self.assertFalse(system.on_a_monitor(-10, 0, 10, 10))

    def test_place_on_the_other_monitor(self):
        """Of windows that fill one and are opened again on the wrong one, already as large as that."""
        for states, column in ((system._MAXIMIZED, 4), (system._FULLSCREEN, 5)):
            with self.subTest(states):
                places = []
                for geometry in ("300x200+1100+100", "300x200+100+100"):
                    pid, window = self.open(geometry)
                    with system._x():
                        system._set_state(window, True, states)
                    self.assertTrue(wait(lambda: system.window_place(pid)[1][column]))
                    time.sleep(0.2)
                    places.append(system.window_place(pid)[1])
                wanted, now = places
                self.assertEqual((wanted[0], wanted[2], now[0], now[2]), (1000, 600, 0, 1000))
                system.set_window_place(pid, "", wanted)
                self.assertTrue(wait(lambda: system.window_place(pid)[1] == wanted))
                system.set_window_place(pid, "", wanted)
                time.sleep(0.2)
                self.assertEqual(system.window_place(pid)[1], wanted)

    # A window can end between one question and the next. In another process, because by default Xlib
    # ends the program.
    ERRORS = """
import ctypes, sys, system_linux as system, threading, tkinter as tk
if sys.argv[1] == "without":
    system._x11.XSetErrorHandler(None)
root = tk.Tk()
gone, done = [0x7654321], threading.Event()
def ask():
    while not done.is_set():
        for window in gone[-3:]:
            system.is_visible(window), system.focus_window(window), system.hide_window(window)
            system.show_window(window), system.set_window_title(window, "x")
            with system._x():
                system._place(window), system._move(window, 1, 2, (3, 4)), system._described(window)
        system.windows_of(1)
threads = [threading.Thread(target=ask) for _ in range(3)]
print("ready", flush=True)
for thread in threads:
    thread.start()
# Tk's own connection: the first field of its windows.
tk_library = ctypes.PyDLL(next(line.split()[-1] for line in open("/proc/self/maps") if "tk" in line.split("/")[-1]
                               and "libt" in line.split("/")[-1]))
tk_library.Tk_MainWindow.restype, tk_library.Tk_MainWindow.argtypes = ctypes.c_void_p, (ctypes.c_void_p,)
connection = ctypes.c_void_p.from_address(tk_library.Tk_MainWindow(root.tk.interpaddr())).value
for turn in range(150):
    top = tk.Toplevel(root)
    root.update()
    gone.append(int(top.wm_frame(), 16))
    top.destroy()
    try:
        tk.Toplevel(root, use=0x7654321)            # an error Tk expects
    except tk.TclError:
        pass
    system._x11.XMapRaised(connection, 0x7654321)   # and one it does not
    system._x11.XSync(connection, False)
done.set()
for thread in threads:
    thread.join()
system._x11.XMapRaised(connection, 0x7654321)       # this answer comes while the program is closing
print("done")
"""

    def test_errors_do_not_end_the_program(self):
        good = python(self.ERRORS, "with")
        self.assertEqual((good.communicate(timeout=30)[0], good.returncode), ("done\n", 0))
        bad = python(self.ERRORS, "without", stderr=subprocess.DEVNULL)
        self.assertEqual((bad.communicate(timeout=30)[0], bad.returncode), ("", 1))

    @unittest.skipUnless(shutil.which("xdotool"), "no xdotool")
    def test_questions(self):
        code = "import system_linux as s; print('ready', flush=True); print(s.{}('Title è', 'Text'))"
        for function, keys, answer in (("ask", "Return", "True"), ("ask", "Tab Return", "False"),
                                       ("ask", "alt+F4", "False"), ("show_error", "Return", "None")):
            with self.subTest(function=function, keys=keys):
                self.open("1500x800+0+0")
                proc = python(code.format(function))
                self.assertTrue(wait(lambda: system.window_place(proc.pid)))
                box = system.windows_of(proc.pid)[0]
                self.assertEqual(box[1:], ("Dialog", "Title è"))
                self.assertTrue(wait(lambda: self.active() == box[0]))
                time.sleep(0.2)
                subprocess.run(["xdotool", "key", *keys.split()])
                self.assertEqual(proc.communicate(timeout=5)[0].strip(), answer)

    def test_no_screen(self):
        code = "import system_linux as s; print('ready', flush=True); print(s.ask('T', 'x'), s.show_error('T', 'x'))"
        env = {key: value for key, value in os.environ.items() if key != "DISPLAY"}
        proc = python(code, env=env, stderr=subprocess.DEVNULL)
        self.assertEqual(proc.communicate(timeout=5)[0].strip(), "False None")


if __name__ == "__main__":
    unittest.main()
