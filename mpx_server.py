"""Sent over SSH to the Linux X server as a short-lived Python 3 command.

Each process owns one X connection and optionally one paired mouse and keyboard. The X server
itself is the registry for the other viewers. No listener or shared file is needed.
"""
import ctypes as c
import json
import os
import re
import select
import signal
import sys
import time

Int, Ptr, Window, Double = c.c_int, c.c_void_p, c.c_ulong, c.c_double
XIAllMasterDevices = XIMasterPointer = XIAddMaster = 1
XIRemoveMaster = XIFloating = 2


class Device(c.Structure):
    _fields_ = [("id", Int), ("name", c.c_char_p), ("use", Int), ("attachment", Int),
                ("enabled", Int), ("count", Int), ("classes", Ptr)]


class Add(c.Structure):
    _fields_ = [("type", Int), ("name", c.c_char_p), ("core", Int), ("enabled", Int)]


class Remove(c.Structure):
    _fields_ = [("type", Int), ("id", Int), ("mode", Int), ("pointer", Int), ("keyboard", Int)]


class Buttons(c.Structure):
    _fields_ = [("length", Int), ("mask", c.POINTER(c.c_ubyte))]


class XError(c.Structure):
    _fields_ = [("type", Int), ("display", Ptr), ("resource", c.c_ulong), ("serial", c.c_ulong),
                ("code", c.c_ubyte), ("request", c.c_ubyte), ("minor", c.c_ubyte)]


class Crossing(c.Structure):
    """XCrossingEvent. Allocate a whole XEvent for XSendEvent."""
    _fields_ = [("type", Int), ("serial", c.c_ulong), ("synthetic", Int), ("display", Ptr),
                ("window", Window), ("root", Window), ("child", Window), ("time", c.c_ulong),
                ("x", Int), ("y", Int), ("rx", Int), ("ry", Int), ("mode", Int), ("detail", Int),
                ("same_screen", Int), ("focus", Int), ("state", c.c_uint)]


class Event(c.Union):
    _fields_ = [("crossing", Crossing), ("pad", c.c_long * 24)]


def bind(library, name, result, *args):
    func = getattr(library, name)
    func.argtypes, func.restype = args, result
    return func


class Keyboard:
    """Input on the master keyboard paired with this X client's pointer."""

    SHIFT, LEVEL3 = 0xffe1, 0xfe03

    def __init__(self, x, xi, xt, display, root):
        self.display, self.root = display, root
        self.id = 0
        self.held = {}
        self.maps = {}
        self.inject = bind(xt, "XTestFakeKeyEvent", Int, Ptr, c.c_uint, Int, c.c_ulong)
        self.code = bind(x, "XKeysymToKeycode", c.c_ubyte, Ptr, c.c_ulong)
        self.lookup = bind(x, "XkbLookupKeySym", Int, Ptr, c.c_ubyte, c.c_uint, Ptr, Ptr)
        self.modifier = bind(x, "XkbKeysymToModifiers", c.c_uint, Ptr, c.c_ulong)
        self.lock_mods = bind(x, "XkbLockModifiers", Int, Ptr, c.c_uint, c.c_uint, c.c_uint)
        self.translate = bind(x, "XTranslateCoordinates", Int, Ptr, Window, Window, Int, Int, Ptr, Ptr, Ptr)
        self.properties = bind(x, "XListProperties", c.POINTER(c.c_ulong), Ptr, Window, Ptr)
        self.free = bind(x, "XFree", Int, Ptr)
        self.set_focus = bind(xi, "XISetFocus", Int, Ptr, Int, Window, c.c_ulong)
        self.get_focus = bind(xi, "XIGetFocus", Int, Ptr, Int, Ptr)
        self.wm_state = bind(x, "XInternAtom", c.c_ulong, Ptr, c.c_char_p, Int)(display, b"WM_STATE", 0)

    def focus(self, x, y):
        # Look through a window manager's decoration frame to the application.
        # Only a click can change our target. Hovering over a peer's window
        # must never redirect subsequent text to it.
        d, current = self.display, self.root
        child, dx, dy = Window(), Int(), Int()
        target = 0
        for _ in range(32):
            if not self.translate(d, self.root, current, x, y, c.byref(dx), c.byref(dy), c.byref(child)):
                return
            if not child.value:
                break
            current = child.value
            target = target or current
            count = Int()
            props = self.properties(d, current, c.byref(count))
            if props:
                try:
                    atoms = props[:count.value]
                    if self.wm_state in atoms:
                        target = current
                        break
                    if 67 in atoms:  # XA_WM_CLASS, also set on unmanaged windows
                        target = current
                finally:
                    self.free(props)
        if target:
            previous = Window()
            self.get_focus(d, self.id, c.byref(previous))
            if previous.value != target:
                self.set_focus(d, self.id, target, 0)

    def key(self, down, sym):
        if not self.id or down not in (0, 1) or not 0 < sym <= 0x0110ffff:
            raise ValueError("invalid key")
        if down:
            if sym in self.held:
                return True
            code = self.code(self.display, sym)
            if not code:
                return False
            self.held[sym] = code
        else:
            code = self.held.pop(sym, None)
            if code is None:
                return True
        self.inject(self.display, code, down, 0)
        return True

    def layout(self, group, locks):
        # Translate the text produced by the viewer's keyboard to the server's
        # keycodes. Derive Shift and AltGr from XKB without modifying any keymap.
        index = group, locks
        if index not in self.maps:
            d, table = self.display, {}
            level3 = self.modifier(d, self.LEVEL3)
            used, sym = c.c_uint(), c.c_ulong()
            for mods in ((0, 1, level3, level3 | 1) if level3 else (0, 1)):
                state = (group << 13) | locks | mods
                for code in range(8, 256):
                    if self.lookup(d, code, state, c.byref(used), c.byref(sym)) and sym.value:
                        table.setdefault(sym.value, (code, bool(mods & 1), bool(mods & level3)))
            self.maps[index] = table
        return self.maps[index]

    def text(self, sym, group, locks):
        if not self.id or not 0x20 <= sym <= 0x0110ffff:
            raise ValueError("invalid text")
        match = self.layout(group, locks).get(sym)
        # Italian keyboards put both è and é on one key. Uppercase variants
        # can require Lock as well as Shift. Affect only our virtual keyboard.
        lock_mask = 2
        toggle = match is None
        if toggle:
            match = self.layout(group, locks ^ lock_mask).get(sym)
            if match is None:
                return False
        code, shift, altgr = match
        d = self.display
        temporary = []
        shifts = [self.held[k] for k in (self.SHIFT, 0xffe2) if k in self.held]
        if shift and not shifts:
            temporary.append((self.code(d, self.SHIFT), 1))
        if not shift:
            temporary.extend((held, 0) for held in shifts)
        if altgr:
            temporary.append((self.code(d, self.LEVEL3), 1))
        if any(not key for key, _ in temporary):
            return False
        if toggle and not self.lock_mods(d, self.id, lock_mask, (locks ^ lock_mask) & lock_mask):
            return False
        try:
            for key, state in temporary:
                self.inject(d, key, state, 0)
            self.inject(d, code, 1, 0)
            self.inject(d, code, 0, 0)
        finally:
            for key, state in reversed(temporary):
                self.inject(d, key, 1 - state, 0)
            if toggle:
                self.lock_mods(d, self.id, lock_mask, locks & lock_mask)
        return True

    def release(self):
        for code in reversed(list(self.held.values())):
            self.inject(self.display, code, 0, 0)
        self.held.clear()


class Pointers:
    def __init__(self):
        x, xi, xt = (c.CDLL(lib) for lib in ("libX11.so.6", "libXi.so.6", "libXtst.so.6"))
        self.sync = bind(x, "XSync", Int, Ptr, Int)
        self.free = bind(x, "XFree", Int, Ptr)
        self.close_display = bind(x, "XCloseDisplay", Int, Ptr)
        self.grab = bind(x, "XGrabServer", Int, Ptr)
        self.ungrab = bind(x, "XUngrabServer", Int, Ptr)
        self.devices = bind(xi, "XIQueryDevice", c.POINTER(Device), Ptr, Int, Ptr)
        self.free_devices = bind(xi, "XIFreeDeviceInfo", None, Ptr)
        self.change = bind(xi, "XIChangeHierarchy", Int, Ptr, Ptr, Int)
        self.choose = bind(xi, "XISetClientPointer", Int, Ptr, Window, Int)
        self.selected = bind(xi, "XIGetClientPointer", Int, Ptr, Window, Ptr)
        self.query = bind(xi, "XIQueryPointer", Int, Ptr, Int, Window, *([Ptr] * 9))
        self.move = bind(xt, "XTestFakeMotionEvent", Int, Ptr, Int, Int, Int, c.c_ulong)
        self.notify = bind(x, "XSendEvent", Int, Ptr, Window, Int, c.c_long, Ptr)
        self.button = bind(xt, "XTestFakeButtonEvent", Int, Ptr, c.c_uint, Int, c.c_ulong)
        self.display = d = bind(x, "XOpenDisplay", Ptr, c.c_char_p)(None)
        if not d:
            raise RuntimeError("no display")
        self.root = bind(x, "XDefaultRootWindow", Window, Ptr)(d)
        self.error = False
        extension = bind(x, "XQueryExtension", Int, Ptr, c.c_char_p, Ptr, Ptr, Ptr)
        self.xi_opcode = Int()
        if not extension(d, b"XInputExtension", c.byref(self.xi_opcode), c.byref(Int()), c.byref(Int())):
            raise RuntimeError("XInput required")
        self.handler = c.CFUNCTYPE(Int, Ptr, c.POINTER(XError))(self.on_error)
        bind(x, "XSetErrorHandler", Ptr, Ptr)(self.handler)
        major, minor = Int(2), Int(0)
        if bind(xi, "XIQueryVersion", Int, Ptr, Ptr, Ptr)(d, c.byref(major), c.byref(minor)) or major.value < 2:
            raise RuntimeError("XInput 2 required")
        if not bind(xt, "XTestQueryExtension", Int, Ptr, Ptr, Ptr, Ptr, Ptr)(d, *[c.byref(Int()) for _ in range(4)]):
            raise RuntimeError("XTEST required")
        self.name = None
        self.id = self.mask = 0
        self.keyboard = Keyboard(x, xi, xt, d, self.root)
        self.last_pos = None
        self.core = 0
        self.hover = None
        self.cancelled = False

    def on_error(self, display, event):
        err = event.contents
        # A tooltip can vanish during ListProperties, SendEvent or
        # TranslateCoords. A peer can leave during XIQueryPointer (which
        # already reports failure to its caller). Neither invalidates input.
        if err.code == 3 and err.request in (21, 25, 40):  # BadWindow
            return 0
        if err.request == self.xi_opcode.value and err.minor == 40:
            return 0
        self.error = True
        return 0

    def masters(self):
        count = Int()
        items = self.devices(self.display, XIAllMasterDevices, c.byref(count))
        if not items:
            raise RuntimeError("cannot list devices")
        try:
            return {p.name: (p.id, p.attachment) for p in items[:count.value]
                    if p.use == XIMasterPointer and p.enabled}
        finally:
            self.free_devices(items)

    def start(self, name):
        devices = self.masters()
        self.core = devices.get(b"Virtual core pointer", (0, 0))[0]
        if name + b" pointer" in devices:
            raise RuntimeError("duplicate name")
        d = self.display
        self.name = name + b" pointer"
        if self.change(d, c.byref(Add(XIAddMaster, name, 1, 1)), 1):
            raise RuntimeError("cannot create master")
        self.id, self.keyboard.id = self.masters()[self.name]
        # Window None selects a pointer for THIS client only. XTEST then
        # generates events on its private slave device, including during drags.
        self.choose(d, 0, self.id)
        self.check_selected()

    def check_selected(self):
        chosen = Int()
        if (not self.selected(self.display, 0, c.byref(chosen)) or chosen.value != self.id or self.error):
            raise RuntimeError("independent pointer unavailable")

    def widget(self, x, y):
        """Return the top-level and deepest child at this point on the root."""
        top, current = 0, self.root
        child, dx, dy = Window(), Int(), Int()
        for _ in range(32):
            if not self.keyboard.translate(self.display, self.root, current, x, y,
                                           c.byref(dx), c.byref(dy), c.byref(child)):
                return None
            if not child.value:
                return (top, current, dx.value, dy.value) if top else None
            current = child.value
            top = top or current

    def enter(self, widget, x, y):
        # Some core X11 toolkits track just one hovered control per application.
        # Refresh the child *under* this cursor, without warping the other mouse,
        # sending any synthetic clicks or changing another client's pointer.
        if not widget or widget[0] == widget[1]:
            return
        _, target, dx, dy = widget
        event = Event()
        # EnterNotify, NotifyNormal, NotifyNonlinear, EnterWindowMask
        event.crossing = Crossing(7, 0, 1, self.display, target, self.root, 0, 0,
                                  dx, dy, x, y, 0, 3, 1, 0, 0)
        self.notify(self.display, target, 0, 1 << 4, c.byref(event))

    def restore_hover(self, x, y, released):
        # Keep the ordinary VNC user's stationary widget usable even if an MPX
        # mouse has just crossed a button in that same application.
        if not self.core:
            return
        core = self.position(self.core, child_window=True)
        if not core or not core[3]:
            self.hover = None
            return
        cx, cy, _, top = core
        here = self.widget(x, y)
        before, self.hover = self.hover, here[:2] if here else None
        if before == self.hover and not released:
            return
        if (here and here[0] == top) or (before and before[0] == top):
            other = self.widget(cx, cy)
            if other and other[0] == top and (not here or other[1] != here[1]):
                self.enter(other, cx, cy)

    def press(self, x, y, mask, last):
        # A core toolkit can track just one pressed widget. Do not let a
        # quick MPX tap straddle a normal user's click in the same window.
        here = self.widget(x, y)
        if not here:
            self.transition(x, y, mask, True)
            return
        d = self.display
        peers = [dev for dev, _ in self.masters().values() if dev != self.id]

        def competing():
            states = [self.position(dev, child_window=True) for dev in peers]
            return [s for s in states if s and s[3] == here[0]]

        end = time.monotonic() + 0.10
        if last and here[0] != here[1] and self.core:
            shared = self.position(self.core, child_window=True)
            if shared and shared[3] == here[0] and not shared[2] & 7:
                # Any next packet (motion, release, key) ends this grace
                # period immediately. No lock is held during either wait.
                select.select([0], [], [], .075)
        while True:
            same = competing()
            if time.monotonic() < end and any(s[2] & 7 for s in same):
                time.sleep(.003)
                continue
            current = self.widget(x, y)
            if not current or current[:2] != here[:2]:
                # Do not replay a delayed click on a new window.
                self.cancelled = True
                return
            # Our device can disappear during the wait. Do not send a
            # pending press via the server's fallback core device.
            self.check_selected()
            if not same:
                if len(peers) > 1:
                    self.enter(current, x, y)
                self.transition(x, y, mask, True)
                return
            # Only serialize contested presses. Keep tree walks, focus
            # changes and all waiting outside the short X11 transaction.
            self.keyboard.focus(x, y)
            self.grab(d)
            try:
                if time.monotonic() < end and any(s[2] & 7 for s in competing()):
                    continue
                self.check_selected()
                self.enter(current, x, y)
                self.transition(x, y, mask, True, focused=True)
                return
            finally:
                self.ungrab(d)
                self.sync(d, 0)

    def transition(self, x, y, mask, press=False, focused=False):
        released = self.mask & 7 and not mask & 7
        moved = self.last_pos != (x, y)
        if moved or press:  # an application may have warped this pointer
            self.move(self.display, -1, x, y, 0)
            self.last_pos = x, y
        if press and not focused:
            self.keyboard.focus(x, y)
        for i in range(7):
            bit = 1 << i
            if (self.mask ^ mask) & bit:
                self.button(self.display, i + 1, int(bool(mask & bit)), 0)
        self.mask = mask
        if not mask and (moved or released):
            self.restore_hover(x, y, released)

    def send(self, x, y, mask, *, last=False):
        if not self.id or not (0 <= x < 65536 and 0 <= y < 65536 and 0 <= mask < 128):
            raise ValueError("invalid input")
        if self.cancelled:
            self.cancelled = bool(mask & 7)
            return
        self.check_selected()
        if mask & 7 and not self.mask & 7:
            self.press(x, y, mask, last)
        else:
            self.transition(x, y, mask)

    def input(self, line, last=False):
        if not self.id:
            raise ValueError("view only")
        if line.startswith(b"k "):
            self.check_selected()
            down, sym = map(int, line.split()[1:])
            return self.keyboard.key(down, sym)
        if line.startswith(b"t "):
            self.check_selected()
            state = self.position(self.id, keyboard=True)
            return state is not None and self.keyboard.text(int(line[2:]), *state)
        self.send(*map(int, line.split()), last=last)
        return True

    def position(self, device, keyboard=False, child_window=False):
        root, child, x, y, wx, wy = Window(), Window(), Double(), Double(), Double(), Double()
        buttons, mods, group = Buttons(), (Int * 4)(), (Int * 4)()
        ok = self.query(self.display, device, self.root,
                        *[c.byref(v) for v in (root, child, x, y, wx, wy, buttons, mods, group)])
        try:
            if ok:
                if keyboard:
                    return group[3], mods[2]
                pos = int(x.value), int(y.value), buttons.mask[0] >> 1 if buttons.length else 0
                return (*pos, child.value) if child_window else pos
        finally:
            if buttons.mask:
                self.free(buttons.mask)

    def snapshot(self):
        rows = []
        devices = self.masters()
        if self.name and devices.get(self.name) != (self.id, self.keyboard.id):
            raise RuntimeError("pointer removed")
        for name, (device, _) in devices.items():
            match = re.fullmatch(rb"VTM-([0-9a-f]{12})-([A-Za-z0-9_.-]{1,64}) pointer", name)
            if match:
                pos = self.position(device)
                if self.error or pos is None:
                    self.error = False
                    if device == self.id:
                        raise RuntimeError("cannot read own pointer")
                    continue
                rows.append([match[1].decode(), match[2].decode(), *pos])
        return rows

    def close(self):
        d = self.display
        try:
            if self.name:
                # The server may already have reused a device number. Only
                # remove the master we created, checking its name atomically.
                self.grab(d)
                try:
                    device, _ = self.masters().get(self.name, (0, 0))
                    if device and (not self.id or device == self.id):
                        # Let applications finish a drag even if SSH disconnected mid-click.
                        chosen = Int()
                        if self.selected(d, 0, c.byref(chosen)) and chosen.value == device:
                            self.keyboard.release()
                            for i in range(7):
                                if self.mask & (1 << i):
                                    self.button(d, i + 1, 0, 0)
                            self.sync(d, 0)
                        change = Remove(XIRemoveMaster, device, XIFloating, 0, 0)
                        self.change(d, c.byref(change), 1)
                finally:
                    self.ungrab(d)
                    self.sync(d, 0)
        finally:
            self.close_display(d)


class Reports:
    """Keep only the latest peer state while the SSH reader catches up."""

    def __init__(self):
        self.pending = b""
        self.unmapped = False

    def flush(self, rows=None):
        # Finish even partial lines in order. Never block a button release
        # on an overlay update or flood SSH with stale positions.
        if not self.pending:
            if self.unmapped:
                self.pending = b"VTM:unmapped\n"
                self.unmapped = False
            if rows is not None:
                self.pending += ("VTM:peers " + json.dumps(rows) + "\n").encode()
        elif rows is not None:
            rows = None
        if self.pending:
            try:
                self.pending = self.pending[os.write(1, self.pending):]
            except BlockingIOError:
                pass
        return rows is not None


def serve(pointers, clipboard=None):
    # A stalled reader must not strand a pressed button or block cleanup.
    os.set_blocking(1, False)
    reports = Reports()
    pending, previous = b"", None
    now = time.monotonic()
    next_frame = last_report = 0
    deadline = now + 15
    while now < deadline:
        if now >= next_frame:
            rows = pointers.snapshot()
            if clipboard and not reports.pending:
                reports.pending = clipboard.take()
            if reports.flush(rows if rows != previous or now - last_report >= 2 else None):
                previous, last_report = rows, now
            next_frame = now + 0.05
        if select.select([0], [], [], max(0, next_frame - time.monotonic()))[0]:
            data = os.read(0, 4096)
            if not data:
                return
            *lines, pending = (pending + data).split(b"\n")
            if len(pending) > (350000 if clipboard else 40):
                raise ValueError("invalid input")
            for index, line in enumerate(lines):
                if clipboard and line.startswith(b"c "):
                    if pointers.id:
                        clipboard.put(line[2:])
                    continue
                if line != b"." and not pointers.input(line, last=index + 1 == len(lines)):
                    reports.unmapped = True
            pointers.sync(pointers.display, 0)
            if pointers.error:
                raise RuntimeError("input failed")
            deadline = time.monotonic() + 15
        now = time.monotonic()


def stop(signum, frame):
    raise SystemExit


def main():
    pointers = Pointers()
    try:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, stop)
        if sys.argv[1] != "-":
            pointers.start(sys.argv[1].encode("ascii"))
        serve(pointers)
    finally:
        pointers.close()


if __name__ == "__main__":
    main()
