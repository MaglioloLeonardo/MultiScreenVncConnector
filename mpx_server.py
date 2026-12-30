"""Sent over SSH to the Linux X server as a short-lived Python 3 command.

Each process owns one X connection and optionally one master pointer. The X server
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


def bind(library, name, result, *args):
    func = getattr(library, name)
    func.argtypes, func.restype = args, result
    return func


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
        self.button = bind(xt, "XTestFakeButtonEvent", Int, Ptr, c.c_uint, Int, c.c_ulong)
        self.display = d = bind(x, "XOpenDisplay", Ptr, c.c_char_p)(None)
        if not d:
            raise RuntimeError("no display")
        self.root = bind(x, "XDefaultRootWindow", Window, Ptr)(d)
        self.error = False
        # A peer can leave between XIQueryDevice and XIQueryPointer.
        self.handler = c.CFUNCTYPE(Int, Ptr, Ptr)(self.on_error)
        bind(x, "XSetErrorHandler", Ptr, Ptr)(self.handler)
        major, minor = Int(2), Int(0)
        if bind(xi, "XIQueryVersion", Int, Ptr, Ptr, Ptr)(d, c.byref(major), c.byref(minor)) or major.value < 2:
            raise RuntimeError("XInput 2 required")
        if not bind(xt, "XTestQueryExtension", Int, Ptr, Ptr, Ptr, Ptr, Ptr)(d, *[c.byref(Int()) for _ in range(4)]):
            raise RuntimeError("XTEST required")
        self.name = None
        self.id = self.mask = 0

    def on_error(self, display, event):
        self.error = True
        return 0

    def masters(self):
        count = Int()
        items = self.devices(self.display, XIAllMasterDevices, c.byref(count))
        if not items:
            raise RuntimeError("cannot list devices")
        try:
            return {p.name: p.id for p in items[:count.value] if p.use == XIMasterPointer and p.enabled}
        finally:
            self.free_devices(items)

    def start(self, name):
        if name + b" pointer" in self.masters():
            raise RuntimeError("duplicate name")
        d = self.display
        self.name = name + b" pointer"
        if self.change(d, c.byref(Add(XIAddMaster, name, 1, 1)), 1):
            raise RuntimeError("cannot create master")
        self.id = self.masters()[self.name]
        # Window None selects a pointer for THIS client only. XTEST then
        # generates events on its private slave device, including during drags.
        self.choose(d, 0, self.id)
        self.check_selected()

    def check_selected(self):
        chosen = Int()
        if (not self.selected(self.display, 0, c.byref(chosen)) or chosen.value != self.id or self.error):
            raise RuntimeError("independent pointer unavailable")

    def send(self, x, y, mask):
        if not self.id or not (0 <= x < 65536 and 0 <= y < 65536 and 0 <= mask < 128):
            raise ValueError("invalid input")
        self.check_selected()
        self.move(self.display, -1, x, y, 0)
        for i in range(7):
            bit = 1 << i
            if (self.mask ^ mask) & bit:
                self.button(self.display, i + 1, int(bool(mask & bit)), 0)
        self.mask = mask

    def position(self, device):
        root, child, x, y, wx, wy = Window(), Window(), Double(), Double(), Double(), Double()
        buttons, mods, group = Buttons(), (Int * 4)(), (Int * 4)()
        ok = self.query(self.display, device, self.root,
                        *[c.byref(v) for v in (root, child, x, y, wx, wy, buttons, mods, group)])
        try:
            if ok:
                return int(x.value), int(y.value), buttons.mask[0] >> 1 if buttons.length else 0
        finally:
            if buttons.mask:
                self.free(buttons.mask)

    def snapshot(self):
        rows = []
        devices = self.masters()
        if self.name and devices.get(self.name) != self.id:
            raise RuntimeError("pointer removed")
        for name, device in devices.items():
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
                    device = self.masters().get(self.name)
                    if device and (not self.id or device == self.id):
                        # Let applications finish a drag even if SSH disconnected mid-click.
                        chosen = Int()
                        if self.mask and self.selected(d, 0, c.byref(chosen)) and chosen.value == device:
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


def serve(pointers):
    # A stalled reader must not strand a pressed button or block cleanup.
    os.set_blocking(1, False)
    pending, previous = b"", None
    now = time.monotonic()
    next_frame = last_report = 0
    deadline = now + 15
    while now < deadline:
        if now >= next_frame:
            rows = pointers.snapshot()
            if rows != previous or now - last_report >= 2:
                data = ("VTM:peers " + json.dumps(rows) + "\n").encode()
                if os.write(1, data) != len(data):
                    return
                previous, last_report = rows, now
            next_frame = now + 0.05
        if select.select([0], [], [], max(0, next_frame - time.monotonic()))[0]:
            data = os.read(0, 4096)
            if not data:
                return
            *lines, pending = (pending + data).split(b"\n")
            if len(pending) > 40:
                raise ValueError("invalid input")
            for line in lines:
                if line != b".":
                    pointers.send(*map(int, line.split()))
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
