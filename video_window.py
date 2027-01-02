"""Local SDL viewer for Wolf, VNC with UDP video, and compatibility sessions.

Wolf requires no VNC service. Video, input and clipboard all terminate in
this same viewer, so shortcuts, local controls and MPX work on either route.
"""
from __future__ import annotations

import collections
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass

from cursor_overlay import CursorOverlay
from pointer_session import PointerSession
from viewer_controls import Toolbar, matches_key

FPS = 30                # frames per second
KEY_SECONDS = 10        # time between complete frames; 0 = all complete, much more bandwidth
DROP_WAIT = 5           # seconds the window waits to be closed by the program when the tunnel drops
STALL = 30              # seconds without a byte in the middle of an image: the connection is lost


class VideoError(Exception):
    """Something to tell the user."""


@dataclass(frozen=True)
class VideoOptions:
    disp: int
    vnc_port: int       # on this PC, where the tunnel starts
    password: str       # of the VNC server
    name: str = ""
    mbit: int = 8       # most bandwidth used; keep it below the server's upload
    quality: int = 23   # 18 = nearly perfect, 30 = lighter
    fullscreen: bool = False
    view_only: bool = False
    user: str = ""      # who logs in on the server
    users: tuple[str, ...] = ()     # the other user names the program can log in with
    images: tuple[int, int] | None = None   # without compression: levels of zlib and JPEG, from 0 to 9
    fit: bool = True    # False = the display at its full size, even when it is larger than the window
    icon: tuple = ()    # of the window, 32 by 32: colours and corners of its rectangles
    show_remote_cursor: bool = False
    independent_pointers: bool = False
    settings: str = ""    # preferences shared with the manager
    media_host: str = ""
    backend: str = "legacy"
    rustdesk: bool = False
    tailscale: bool = False
    service_ip: str = ""  # remote bind address when the receiver uses an application-local bridge


# ───────────────────────── Command run on the server ─────────────────────────
def find_screen_script(disp: int, port: int, *, pointer=False) -> str:
    """First part of the remote command: finds the X screen to capture.

    Its number may differ from the port's (port 6002 but screen :2, for example), so it is read from
    the VNC server listening on that port, along with its authorization file. If the screen does not
    exist, it writes what it found on stderr.

    X lets in only those who have the screen's key, normally a file that only its own user can read.
    If no key works it writes whose screen it is, so that the program can try again as that user.
    """
    probe = (
        "DISPLAY=\"$D\" python3 -I -c 'import ctypes as c; x = c.CDLL(\"libX11.so.6\"); "
        "x.XOpenDisplay.restype = c.c_void_p; exit_code = int(not x.XOpenDisplay(None)); "
        "raise SystemExit(exit_code)'"
        if pointer else
        "ffmpeg -nostdin -hide_banner -loglevel error -f x11grab -video_size 16x16 -i $D -frames:v 1 -f null -"
    )
    # When a different account owns TigerVNC, /proc and ss may hide
    # its arguments. Only apply the standard mapping to manager ports.
    fallback = ""
    if disp in range(102, 106) and port == 5900 + disp:
        # Keep the older same-number installations working too.
        fallback = (f'if [ -z "$D" ] && [ ! -S /tmp/.X11-unix/X{disp} ] '
                    f'&& [ -S /tmp/.X11-unix/X{disp-100} ]; then D=:{disp-100}; fi; ')
    return (
        f"I=$(ss -Hltnp 'sport = :{port}' 2>/dev/null | grep -o 'pid=[0-9]*'"
        " | head -n 1 | cut -d= -f2); "
        f"[ -n \"$I\" ] || I=$(pgrep -f '[-]rfbport {port}' | head -n 1); "
        "D=; A=; K=; "
        "if [ -n \"$I\" ] && [ -r /proc/$I/cmdline ]; then "
        "set -- $(tr '\\0' ' ' </proc/$I/cmdline); "
        "while [ $# -gt 0 ]; do case $1 in "
        ":[0-9]*) D=${D:-$1};; -display) D=$2;; -auth) A=$2;; "
        "esac; shift; done; "
        "[ -n \"$D\" ] || D=$(tr '\\0' '\\n' </proc/$I/environ 2>/dev/null"
        " | sed -n 's/^DISPLAY=//p'); "
        "[ -r /proc/$I/environ ] && K=$(tr '\\0' '\\n' </proc/$I/environ"
        " | sed -n 's/^XAUTHORITY=//p'); fi; "
        f"{fallback}D=${{D:-:{disp}}}; "
        "N=${D#:}; N=${N%%.*}; "
        "if [ ! -S /tmp/.X11-unix/X$N ]; then echo VTM:noscreen >&2; "
        "{ echo Screen wanted: $D; "
        "echo Screens present: $(ls /tmp/.X11-unix 2>/dev/null); "
        f"echo Program on port {port}: "
        "$(ps -o user=,comm= -p ${I:-0} 2>/dev/null); "
        "ps -eo user=,args= | grep -E '[X][a-z0-9]*vnc|[x]11vnc|[x]0vnc|"
        f"[w]ayvnc|[d]ocker-proxy.* {port} ' "
        "| sed 's/-passwd [^ ]*/-passwd ***/' | cut -c1-110 | head -n 6; "
        "} >&2; exit 4; fi; "
        "R=; for k in \"$A\" \"$K\" \"/etc/vtm-wolf/users/$(id -un)/Xauthority\" '' \"$HOME/.Xauthority\"; do "
        "unset XAUTHORITY; "
        "if [ -n \"$k\" ]; then [ -f \"$k\" ] && [ -r \"$k\" ] || continue; export XAUTHORITY=\"$k\"; fi; "
        f"W=$({probe} 2>&1) && {{ R=1; break; }}; done; "
        "if [ -z \"$R\" ]; then "
        # The VNC server can see the screen, so its user is the right one.
        "U=$(ps -o user:32= -p ${I:-0} 2>/dev/null); "
        "echo \"VTM:denied ${U:-$(stat -c %U /tmp/.X11-unix/X$N 2>/dev/null)}\" >&2; "
        "echo \"$W\" >&2; exit 5; fi; "
    )


def video_script(options: VideoOptions, remote_port: int, width: int, height: int, *, udp=False) -> str:
    """Command run on the server: captures the display, compresses it and sends it.

    It tries NVENC (NVIDIA), then VAAPI (Intel/AMD), then the processor if no graphics card can be
    used. The "VTM:" lines on stderr say what it chose.
    """
    limit = f"-maxrate {options.mbit}M -bufsize {max(1, options.mbit * 1000 // 4)}k"
    gop = FPS if udp else (FPS * KEY_SECONDS or 1)
    ff = "ffmpeg -nostdin -hide_banner -loglevel error"
    source = (f"-fflags nobuffer -f x11grab -draw_mouse {int(options.show_remote_cursor and not options.independent_pointers)} "
              f"-framerate {FPS} -video_size {width}x{height} -i $D")
    sample = "-f lavfi -i color=s=640x360:r=30 -frames:v 3"
    target = f"-an -g {gop} -bf 0 -flush_packets 1 -f hevc pipe:1"
    if udp:
        target = "-bsf:v hevc_metadata=aud=insert " + target
    nvenc = (f"-c:v hevc_nvenc -preset p4 -tune ull -rc vbr "
             f"-cq {options.quality} -b:v 0 {limit} -delay 0 -zerolatency 1")
    vaapi = f"-vf format=nv12,hwupload -c:v hevc_vaapi -b:v {options.mbit}M {limit}"
    cpu = (f"-pix_fmt yuv420p -c:v libx265 -preset ultrafast -x265-params log-level=error "
           f"-tune zerolatency -crf {options.quality} {limit}")
    if udp:
        cpu = cpu.replace("log-level=error", "log-level=error:open-gop=0:repeat-headers=1")
    return (
        # A Conda installation can shadow a full distribution FFmpeg with
        # a build lacking X11 capture or HEVC. Keep a working custom build.
        'if [ -x /usr/bin/ffmpeg ] && [ "$(command -v ffmpeg)" != /usr/bin/ffmpeg ]; then '
        "{ ffmpeg -hide_banner -devices 2>/dev/null | grep -qw x11grab && "
        "ffmpeg -hide_banner -encoders 2>/dev/null | grep -Eq 'libx265|hevc_nvenc|hevc_vaapi'; } "
        '|| export PATH="/usr/bin:$PATH"; fi; '
        "command -v ffmpeg >/dev/null || { echo VTM:noffmpeg >&2; exit 3; }; "
        + find_screen_script(options.disp, remote_port) +
        f"E=$({ff} {sample} {nvenc} -f null - 2>&1) && "
        f"{{ echo VTM:nvenc >&2; exec {ff} {source} {nvenc} {target}; }}; "
        "for d in /dev/dri/renderD*; do "
        f"{ff} -vaapi_device $d {sample} {vaapi} -f null - >/dev/null 2>&1 && "
        "{ echo VTM:vaapi >&2; "
        f"exec {ff} -vaapi_device $d {source} {vaapi} {target}; }}; done; "
        f"{ff} {sample} {cpu} -f null - >/dev/null 2>&1 || "
        "{ echo VTM:nohevc >&2; exit 6; }; "
        "echo VTM:cpu $E >&2; "
        f"exec {ff} {source} {cpu} {target}"
    )


# ───────────────────────── VNC: mouse, keyboard, clipboard, images ─────────────────────────
def _table(text):
    return [int(n) - 1 for n in text.split()]


_IP = [b - 1 - 8 * k for b in (58, 60, 62, 64, 57, 59, 61, 63)
       for k in range(8)]
_E = [(4 * i + j - 1) % 32 for i in range(8) for j in range(6)]
_P = _table("16 7 20 21 29 12 28 17 1 15 23 26 5 18 31 10 "
            "2 8 24 14 32 27 3 9 19 13 30 6 22 11 4 25")
_PC1 = _table("57 49 41 33 25 17 9 1 58 50 42 34 26 18 10 2 59 51 43 35 27 19 "
              "11 3 60 52 44 36 63 55 47 39 31 23 15 7 62 54 46 38 30 22 14 6 "
              "61 53 45 37 29 21 13 5 28 20 12 4")
_PC2 = _table("14 17 11 24 1 5 3 28 15 6 21 10 23 19 12 4 26 8 16 7 27 20 13 2 "
              "41 52 31 37 47 55 30 40 51 45 33 48 44 49 39 56 34 53 46 42 50 "
              "36 29 32")
_SBOX = [[int(c, 16) for c in box] for box in (
    "e4d12fb83a6c59070f74e2d1a6cb953841e8d62bfc973a50fc8249175b3ea06d",
    "f18e6b34972dc05a3d47f28ec01a69b50e7ba4d158c6932fd8a13f42b67c05e9",
    "a09e63f51dc7b428d709346a285ecbf1d6498f30b12c5ae71ad069874fe3b52c",
    "7de3069a1285bc4fd8b56f03472c1ae9a690cb7df13e52843f06a1d8945bc72e",
    "2c417ab6853fd0e9eb2c47d150fa3986421bad78f9c5630eb8c71e2d6f09a453",
    "c1af92680d34e75baf427c9561de0b389ef528c3704a1db6432c95fabe17608d",
    "4b2ef08d3c975a61d0b7491ae35c2f8614bdc37eaf6805926bd814a7950fe23c",
    "d2846fb1a93e50c71fd8a374c56b0e927b419ce206adf35821e74a8dfc90356b",
)]

def des_encrypt(key: bytes, block: bytes) -> bytes:
    """DES of one 8-byte block: VNC authentication requires it."""
    def bits(data):
        return [byte >> (7 - i) & 1 for byte in data for i in range(8)]

    k = [bits(key)[i] for i in _PC1]
    b = [bits(block)[i] for i in _IP]
    left, right = b[:32], b[32:]
    for rnd in range(16):
        for _ in range(1 if rnd in (0, 1, 8, 15) else 2):
            k = k[1:28] + k[:1] + k[29:] + k[28:29]
        x = [right[e] ^ k[p] for e, p in zip(_E, _PC2)]
        out = []
        for i in range(8):
            c = x[6 * i:6 * i + 6]
            row, col = c[0] * 2 + c[5], c[1] * 8 + c[2] * 4 + c[3] * 2 + c[4]
            v = _SBOX[i][row * 16 + col]
            out += [v >> 3 & 1, v >> 2 & 1, v >> 1 & 1, v & 1]
        left, right = right, [a ^ out[p] for a, p in zip(left, _P)]
    final = right + left
    res = [0] * 64
    for i, src in enumerate(_IP):
        res[src] = final[i]
    return bytes(int("".join(map(str, res[i:i + 8])), 2) for i in range(0, 64, 8))


class RfbInput:
    """Minimal VNC client: it sends input and asks for images only if told how (`levels`)."""

    def __init__(self, port: int, password: str, on_clipboard, on_close, levels=None, on_image=None,
                 show_remote_cursor=False):
        self.password, self.on_clipboard, self.on_close = password, on_clipboard, on_close
        self.levels, self.on_image = levels, on_image
        self.show_remote_cursor = show_remote_cursor
        self.images, self.asked = None, 0.0
        try:
            self.sock = socket.create_connection(("127.0.0.1", port), 10)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.handshake()
            self.sock.settimeout(STALL if levels else None)
        except (OSError, EOFError) as exc:
            raise VideoError(f"The VNC server does not answer through the tunnel (port {port}): "
                             f"the display may be off.\n\n{exc}") from exc
        threading.Thread(target=self.reader, daemon=True).start()

    def recv(self, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            chunk = self.sock.recv(min(65536, n - len(data)))
            if not chunk:
                raise EOFError("connection closed by the VNC server")
            data += chunk
        return bytes(data)

    def reason(self) -> str:
        size, = struct.unpack("!I", self.recv(4))
        return self.recv(min(size, 4096)).decode("latin-1")

    def handshake(self) -> None:
        banner = self.recv(12)
        if not banner.startswith(b"RFB "):
            raise VideoError("What answers on that port is not a VNC server.")
        minor = 3
        if banner >= b"RFB 003.007":
            minor = 8 if banner >= b"RFB 003.008" else 7
        self.sock.sendall(b"RFB 003.%03d\n" % minor)
        if minor == 3:
            security, = struct.unpack("!I", self.recv(4))
            if security == 0:
                raise VideoError("VNC server: " + self.reason())
        else:
            count = self.recv(1)[0]
            if count == 0:
                raise VideoError("VNC server: " + self.reason())
            offered = self.recv(count)
            security = next((t for t in (2, 1) if t in offered), None)
            if security is None:
                raise VideoError("The VNC server requires a kind of access that is not supported "
                                 f"{list(offered)}.\n\nAdd VncAuth to its SecurityTypes.")
            self.sock.sendall(bytes([security]))
        if security == 2:
            # The protocol uses the first 8 characters, with the bits of each byte reversed.
            raw = self.password.encode("latin-1")[:8].ljust(8, b"\0")
            key = bytes(int(f"{c:08b}"[::-1], 2) for c in raw)
            challenge = self.recv(16)
            self.sock.sendall(des_encrypt(key, challenge[:8]) + des_encrypt(key, challenge[8:]))
        if security == 2 or minor == 8:
            if struct.unpack("!I", self.recv(4))[0] != 0:
                why = self.reason() if minor == 8 else "wrong password"
                raise VideoError("The VNC server refused access: " + why)
        self.sock.sendall(b"\x01")          # shared: it does not disconnect the others
        self.width, self.height = struct.unpack("!HH", self.recv(4))
        self.pixel_bytes = self.recv(16)[0] // 8
        self.recv(struct.unpack("!I", self.recv(4))[0])
        if self.levels:
            from rfb_images import Images, setup_messages
            self.images = Images(self.recv, self.width, self.height)
            self.sock.sendall(setup_messages(*self.levels, show_remote_cursor=self.show_remote_cursor))
            self.ask_image(whole=True)
        else:
            self.sock.sendall(struct.pack("!BxHi", 2, 1, 0))    # Raw only

    def ask_image(self, whole: bool = False) -> None:
        """The server answers when something has changed, with all the changes up to then. By asking again
        only after the answer, and not too often, a slow PC or line skips changes instead of lagging."""
        time.sleep(max(0, self.asked + 1 / FPS - time.monotonic()))
        self.asked = time.monotonic()
        self.send(struct.pack("!BBHHHH", 3, not whole, 0, 0, self.images.width, self.images.height))

    def next_message(self) -> int:
        """Kind of the next message. There is none for hours if nothing changes on the display."""
        while True:
            try:
                return self.recv(1)[0]
            except socket.timeout:
                pass

    def reader(self) -> None:
        error = None
        try:
            while True:
                kind = self.next_message()
                if kind == 0 and self.images:
                    size = self.images.width, self.images.height
                    self.images.update()
                    self.on_image()
                    self.ask_image(whole=size != (self.images.width, self.images.height))
                elif kind == 0:             # images nobody asked for: thrown away
                    for _ in range(struct.unpack("!xH", self.recv(3))[0]):
                        _, _, w, h, _ = struct.unpack("!HHHHi", self.recv(12))
                        self.recv(w * h * self.pixel_bytes)
                elif kind == 1:
                    count = struct.unpack("!xHH", self.recv(5))[1]
                    self.recv(6 * count)
                elif kind == 3:
                    size, = struct.unpack("!3xI", self.recv(7))
                    self.on_clipboard(self.recv(size).decode("latin-1"))
                elif kind != 2:             # 2 = bell
                    break
        except (OSError, EOFError):
            pass
        except VideoError as exc:
            error = exc
        self.on_close(error)

    def send(self, data: bytes) -> None:
        try:
            self.sock.sendall(data)
        except OSError:
            pass                            # reader() notices

    def key(self, down: bool, keysym: int) -> None:
        self.send(struct.pack("!BBxxI", 4, down, keysym))

    def pointer(self, x: int, y: int, buttons: int) -> None:
        self.send(struct.pack("!BBHH", 5, buttons, x, y))

    def clipboard(self, text: str) -> None:
        data = text.replace("\r\n", "\n").encode("latin-1", "replace")
        self.send(struct.pack("!B3xI", 6, len(data)) + data)

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def keysym_for(ch: str) -> int:
    code = ord(ch)
    if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
        return code
    return 0x20AC if ch == "\u20ac" else 0x01000000 | code


# ───────────────────────── Window ─────────────────────────
class VideoWindow:
    """`start_stream(script, user)` runs a command on the server. What it returns has `stdout`,
    `messages()` (lines the command writes on stderr), `explain()` (why SSH failed, if it did)
    and `close()`."""

    def __init__(self, options: VideoOptions, remote_port: int, start_stream, start_pointer=None,
                 connected=lambda: None):
        self.connected = connected
        self.closing = threading.Event()
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        # A click that activates a viewer is also the first click in it.
        os.environ.setdefault("SDL_MOUSE_FOCUS_CLICKTHROUGH", "1")
        if sys.platform == "linux":
            # X11 even where there is Wayland, as for the main window: without this, SDL can also end up
            # drawing a window nobody sees. And no OpenGL to show the picture: it is slower on a PC
            # without a graphics card, and it depends on the drivers installed there.
            os.environ.setdefault("SDL_VIDEODRIVER", "x11")
            os.environ.setdefault("SDL_FRAMEBUFFER_ACCELERATION", "0")
        import av
        import pygame
        self.av, self.pg = av, pygame
        self.options, self.remote_port, self.start_stream = options, remote_port, start_stream
        self.start_pointer = start_pointer
        self.pointer_session = None
        self.peers = []
        self.overlay = None
        self.pointer_note = "Connecting independent input..." if options.independent_pointers else ""
        self.stream = None
        self.user = options.user    # who captures the screen
        self.owner = None           # whose screen it is, when the server does not let `user` in
        self.no_screen = False
        self.lock = threading.Lock()
        self.frame = None           # last decoded frame
        self.pending = False        # a "frame" event is already in the queue
        self.frames = self.bytes = 0
        self.video_deadline = None
        self.encoder = None
        self.notes = collections.deque(maxlen=20)
        self.message = "Waiting for the image..." if options.images else "Starting the video..."
        self.message_until = float("inf")
        self.ending = None          # (when, error to show or None) once a connection is lost
        self.buttons = 0
        self.pos = (0, 0)
        self.down = {}              # pressed keys: scancode -> keysym
        self.last_clip = None
        self.full = options.fullscreen
        self.toolbar = Toolbar(self.pg, options.settings, options.disp)
        self.shortcut_down = None
        self.local_cursor = None
        self.windowed = None
        self.redraw_controls = False
        self.view = (0, 0, 1, 1)    # area of the video, relative to the window
        self.cursor = None          # the last one received from the server
        self.events: queue.Queue = queue.Queue()
        self.wake = None

    # ── opening and closing ──
    def run(self) -> None:
        pg = self.pg
        self.rfb = None
        try:
            self.connect()
            # Wolf and UDP already have a decoded frame. A successful RFB
            # handshake alone cannot tell us whether FFmpeg over SSH works.
            if self.options.images or self.options.backend in ("wolf", "udp"):
                self.connected()
            pg.display.init()
            pg.font.init()
            self.wake = pg.event.custom_type()
            self.font = pg.font.Font(None, 24)
            self.label_font = pg.font.Font(None, 18)
            self.set_icon()
            start_full = self.full
            self.full = False
            self.open_window()
            if start_full:
                self.toggle_fullscreen()
            pg.key.set_repeat(400, 33)
            pg.key.start_text_input()
            if self.options.backend in ("wolf", "udp"):
                threading.Thread(target=self.read_media, daemon=True).start()
            elif not self.options.images:
                self.open_stream()
            # Input has its own display probe and owner retry. Start it while
            # the encoder warms up, without replaying clicks from before login.
            self.open_pointer()
            self.loop()
        finally:
            self.closing.set()
            self.release_keys()
            if self.stream is not None:
                self.stream.close()
            if self.pointer_session and self.pointer_session is not self.rfb:
                self.pointer_session.close()
            if self.rfb is not None:
                self.rfb.close()
            pg.quit()

    def connect(self):
        opt = self.options
        if opt.backend == "wolf":
            from wolf_stream import open_wolf
            self.rfb, self.stream, self.frame = open_wolf(opt, opt.media_host, self.start_pointer, self.post)
            self.pointer_session = self.rfb
            self.width, self.height = self.rfb.width, self.rfb.height
            self.encoder = self.stream.encoder
            return
        self.rfb = RfbInput(opt.vnc_port, opt.password, lambda text: self.post("clip", text),
                            lambda error: self.post("vnc_closed", error), opt.images, self.new_image,
                            opt.show_remote_cursor and not opt.independent_pointers)
        self.width, self.height = self.rfb.width, self.rfb.height
        if not opt.images:
            self.width, self.height = self.width & ~1, self.height & ~1
        if opt.backend == "udp":
            from udp_video import open_stream
            self.stream = open_stream(opt, self.remote_port, opt.media_host,
                                      self.width, self.height, self.start_pointer)
            self.encoder = self.stream.encoder or "FFmpeg"
            self.user = self.stream.user

    def read_media(self):
        try:
            while not self.closing.is_set():
                frame = self.stream.read_frame()
                self.bytes = self.stream.bytes
                self.new_frame(frame)
        except OSError as exc:
            if not self.closing.is_set():
                self.post("media_closed", str(exc))

    def open_pointer(self) -> None:
        if self.options.independent_pointers and self.pointer_session is None:
            prefix = find_screen_script(self.options.disp, self.remote_port, pointer=True)
            self.pointer_session = PointerSession(self.options, self.start_pointer, self.post)
            self.pointer_session.open(prefix, self.user)

    def open_stream(self) -> None:
        if self.stream is not None:
            self.stream.close()
        self.notes.clear()
        self.owner = None
        self.video_deadline = time.monotonic() + 15
        self.stream = self.start_stream(
            video_script(self.options, self.remote_port, self.width, self.height), self.user)
        self.err_thread = threading.Thread(target=self.read_messages, daemon=True)
        self.err_thread.start()
        threading.Thread(target=self.read_video, daemon=True).start()

    def set_icon(self) -> None:
        if self.options.icon:
            icon = self.pg.Surface((32, 32), self.pg.SRCALPHA)
            for color, (x0, y0, x1, y1) in self.options.icon:
                icon.fill(color, (x0, y0, x1 - x0, y1 - y0))
            self.pg.display.set_icon(icon)

    def open_window(self) -> None:
        pg = self.pg
        if self.full:
            self.screen = pg.display.set_mode((0, 0), pg.FULLSCREEN)
        else:
            sw, sh = pg.display.get_desktop_sizes()[0]
            sw, sh = sw * 0.95, sh * 0.88
            k = min(1, sw / self.width, sh / self.height) if self.options.fit else 1
            size = int(min(self.width * k, sw)), int(min(self.height * k, sh))
            self.screen = pg.display.set_mode(size, pg.RESIZABLE)
            if self.screen.get_size() != size:      # X11 may ignore it once, on leaving full screen
                pg.event.pump()
                self.screen = pg.display.set_mode(size, pg.RESIZABLE)
        self.set_title()

    def toggle_fullscreen(self):
        pg = self.pg
        self.release_keys()
        self.toolbar.cancel()
        if not self.full:
            self.windowed = (self.screen.get_size(), pg.display.get_window_position())
        # SDL's desktop fullscreen uses the monitor containing the existing
        # window and keeps its normal geometry, even for negative coordinates.
        try:
            window = pg.Window.from_display_module()
            if self.full:
                window.set_windowed()
                if self.windowed:
                    size, pos = self.windowed
                    if window.size != size:
                        window.size = size
                    if window.position != pos:
                        window.position = pos
            else:
                window.set_fullscreen(desktop=True)
            self.full = not self.full
            pg.event.pump()
            self.screen = pg.display.get_surface()
        except (AttributeError, pg.error):
            self.full = not pg.display.is_fullscreen()
            if self.windowed and not self.full:
                size, pos = self.windowed
                self.screen = pg.display.set_mode(size, pg.RESIZABLE)
                pg.display.set_window_position(pos)
            else:
                self.open_window()
        self.redraw_controls = True

    def control_cursor(self, active):
        # A VNC server may hide the local cursor. The controls must always
        # have a visible pointer, including while dragging outside the bar.
        pg = self.pg
        if active and self.local_cursor is None:
            self.local_cursor = (pg.mouse.get_visible(), pg.mouse.get_cursor())
            pg.mouse.set_visible(True)
            try:
                pg.mouse.set_cursor(pg.SYSTEM_CURSOR_ARROW)
            except pg.error:
                pass
        elif not active and self.local_cursor is not None:
            visible, cursor = self.local_cursor
            self.local_cursor = None
            try:
                pg.mouse.set_cursor(cursor)
            except pg.error:
                pass
            pg.mouse.set_visible(visible)

    def set_title(self, extra: str = "") -> None:
        names = {None: "starting", "nvenc": "NVIDIA GPU", "vaapi": "GPU (VAAPI)", "cpu": "CPU, no GPU available"}
        name = f" {self.options.name}" if self.options.name else ""
        extra = (f" as {self.user}" if self.user != self.options.user else "") + extra
        if not self.options.images:
            extra = f" - H.265 - {names.get(self.encoder, self.encoder)}{extra}"
            from client_runtime import route_label
            extra += " - " + route_label(self.options.backend, self.options.rustdesk,
                                          getattr(self.stream, "relayed", False), self.options.tailscale)
        self.pg.display.set_caption(f"Display :{self.options.disp}{name} - {self.width}x{self.height}{extra}")

    # ── other threads ──
    def post(self, kind: str, value=None) -> None:
        self.events.put((kind, value))
        if self.wake is not None:
            try:
                self.pg.event.post(self.pg.event.Event(self.wake))
            except self.pg.error:
                pass                        # window already closed

    def read_messages(self) -> None:
        for line in self.stream.messages():
            if line.startswith("VTM:noscreen"):
                self.no_screen = True       # the details are in the next lines
            elif line.startswith("VTM:denied"):
                self.owner = line[len("VTM:denied"):].strip()
            elif line.startswith("VTM:"):
                self.post("encoder", line[4:])
            else:
                self.notes.append(line)

    def read_video(self) -> None:
        """Decode raw HEVC (Annex B). A pipe read can split or combine access units."""
        pipe = self.stream.stdout
        read = getattr(pipe, "read1", pipe.read)     # never wait for a whole buffer on a quiet screen
        try:
            codec = self.av.CodecContext.create("hevc", "r")
            codec.thread_type = "SLICE"
            codec.flags = int(codec.flags) | 0x80000    # LOW_DELAY
            while True:
                data = read(65536)
                self.bytes += len(data)
                for packet in codec.parse(data):       # also flush the last access unit at EOF
                    for frame in codec.decode(packet):
                        self.new_frame(frame)
                if not data:
                    break
            for frame in codec.decode(None):
                self.new_frame(frame)
        except (OSError, ValueError, self.av.error.FFmpegError) as exc:
            self.notes.append(str(exc))
        self.post("video_closed")

    def new_frame(self, frame) -> None:
        with self.lock:
            self.frame = frame
            self.frames += 1
            wake, self.pending = not self.pending, True
        if wake:                    # if the window is slow, frames are skipped
            self.post("frame")

    def new_image(self) -> None:
        with self.lock:
            wake, self.pending = not self.pending, True
        if wake:
            self.post("frame")

    # ── main loop ──
    def loop(self) -> None:
        pg = self.pg
        mark, count, size = time.monotonic(), 0, 0
        while True:
            motion = None
            redraw = False
            for e in [pg.event.wait(100)] + pg.event.get():
                if e.type == pg.MOUSEMOTION:
                    motion = e.pos
                    continue
                if motion is not None and e.type in (pg.MOUSEBUTTONDOWN, pg.MOUSEBUTTONUP, pg.MOUSEWHEEL,
                                                     pg.KEYDOWN, pg.KEYUP, pg.TEXTINPUT, pg.WINDOWFOCUSLOST):
                    redraw |= self.motion(motion)
                    motion = None
                if e.type == pg.QUIT:
                    return
                if e.type in (pg.WINDOWSIZECHANGED, pg.WINDOWEXPOSED):
                    redraw = True
                self.on_input(e)
            if motion is not None:
                redraw |= self.motion(motion)
            while True:
                try:
                    kind, value = self.events.get_nowait()
                except queue.Empty:
                    break
                redraw |= self.on_message(kind, value)
            now = time.monotonic()
            if self.video_deadline and now >= self.video_deadline and not self.ending:
                raise VideoError("The SSH tunnel opened but no H.265 frame arrived. Check FFmpeg and X11 access.")
            redraw |= self.toolbar.tick(self.screen.get_size(), now) or self.redraw_controls
            self.redraw_controls = False
            self.control_cursor(bool(self.toolbar.pressed or self.toolbar.hover))
            if self.toolbar.error:
                self.message, self.message_until = self.toolbar.error, now + 4
                self.toolbar.error = None
            if self.pointer_session:
                self.pointer_session.check()
            if self.ending and now > self.ending[0]:
                if self.ending[1]:
                    raise self.ending[1]
                return
            if self.message and now > self.message_until:
                self.message = None
                redraw = True
            if redraw:
                self.paint()
            if now - mark >= 1 and self.encoder and not self.ending:
                fps = (self.frames - count) / (now - mark)
                mbit = (self.bytes - size) * 8e-6 / (now - mark)
                self.set_title(f" - {fps:.0f} fps, {mbit:.1f} Mbit/s")
                mark, count, size = now, self.frames, self.bytes

    def on_message(self, kind: str, value) -> bool:
        if kind == "frame":
            if self.video_deadline is not None:
                self.video_deadline = None
                self.connected()
            if self.message_until == float("inf"):
                self.message = None
            if self.options.images:
                self.follow_server()
        elif kind == "peers":
            self.peers = value
            self.pointer_note = ""
        elif kind == "unmapped":
            self.message = "Key unavailable on the remote keyboard layout."
            self.message_until = time.monotonic() + 4
        elif kind == "media_closed" or (kind == "pointer_error" and self.options.backend == "wolf"):
            self.ending = (time.monotonic(), VideoError(value))
        elif kind == "pointer_error":
            self.peers = []
            self.down.clear()
            self.buttons = 0
            self.pointer_note = value
        elif kind == "clip":
            self.last_clip = value
            try:
                self.pg.scrap.put_text(value.replace("\n", os.linesep))
            except self.pg.error:
                pass
        elif kind == "encoder":
            name, _, why = value.partition(" ")
            if name == "noffmpeg":
                raise VideoError("ffmpeg is missing on the server. Install it there with:\n\n"
                                 "sudo apt install ffmpeg")
            if name == "nohevc":
                raise VideoError("The server needs FFmpeg with an H.265 encoder "
                                 "(hevc_nvenc, hevc_vaapi or libx265).")
            self.encoder = name
            self.set_title()
            if name == "cpu":
                why = re.sub(r"\[[^]]*\] *", "", why)
                self.message = f"No GPU available on the server, using its CPU. {why}"[:90]
                self.message_until = time.monotonic() + 10
        elif kind == "vnc_closed":
            if self.pointer_session:
                self.pointer_session.close()
            # Tunnel or display closed. If the line dropped, the program closes this window and
            # opens it again when the tunnel is back: it only has to find it still here.
            self.ending = (time.monotonic(), value) if value else (time.monotonic() + DROP_WAIT, None)
            self.message, self.message_until = "Connection lost.", float("inf")
        elif kind == "video_closed" and not self.ending:
            self.err_thread.join(timeout=1)
            if self.owner != self.user and self.owner in self.options.users:
                self.message = f"This display belongs to {self.owner}: capturing it as {self.owner}..."
                self.user = self.owner
                self.set_title()
                self.open_stream()
                return True
            detail = "The video stream stopped."
            if self.no_screen:
                detail = "The VNC server answers, but there is no screen to capture on the server."
            elif self.owner is not None:
                detail = f"The server does not let {self.user} capture this display."
                if self.owner not in ("", "UNKNOWN", "root", self.user):
                    detail += (f"\n\nIt belongs to {self.owner}. For compression, choose or add {self.owner} "
                               "as the user, at the top of the main window.")
            detail = self.stream.explain() or detail
            if self.user != self.options.user:
                detail = f"This display belongs to {self.user}, so I tried to capture it as {self.user}.\n\n{detail}"
            text = "\n".join(self.notes)
            # If the tunnel dropped too, "vnc_closed" comes shortly and this error does not count.
            self.ending = time.monotonic() + 2, VideoError(detail + (f"\n\n{text}" if text else ""))
            self.message, self.message_until = detail, float("inf")
        return True

    def follow_server(self) -> None:
        """Without compression the server can change the size of the display and the shape of the mouse."""
        pg, images = self.pg, self.rfb.images
        if (images.width, images.height) != (self.width, self.height):
            self.width, self.height = images.width, images.height
            if not self.full:
                self.open_window()
        if not self.options.independent_pointers and images.cursor is not self.cursor and self.local_cursor is None:
            self.cursor = images.cursor
            shape, spot = self.cursor
            pg.mouse.set_visible(shape is not None)
            if shape is not None:
                pg.mouse.set_cursor(spot, shape)

    def lay_out(self, mouse) -> None:
        window = self.pg.display.get_surface().get_size()
        k = min(window[0] / self.width, window[1] / self.height) if self.options.fit else 1
        size = max(2, round(self.width * k)), max(2, round(self.height * k))
        # A display larger than the window moves with the mouse: on the edge of the window there is
        # always the edge of the display.
        x, y = ((s - n) // 2 if n <= s else round((s - n) * min(max(m / (s - 1), 0), 1))
                for s, n, m in zip(window, size, mouse))
        self.view = (x, y, *size)

    def paint(self) -> None:
        with self.lock:
            frame, self.pending = self.frame, False
        self.screen = self.pg.display.get_surface()
        self.lay_out(self.pg.mouse.get_pos())
        x, y, w, h = self.view
        if self.rfb.images:
            self.paint_images()
        elif frame is not None:
            rgb = frame.reformat(width=w, height=h, format="rgb24")
            plane = rgb.planes[0]
            image = self.pg.image.frombuffer(memoryview(plane), (w, h), "RGB", plane.line_size)
            if x or y:
                self.screen.fill("black")
            self.screen.blit(image, (x, y))
        else:
            self.screen.fill("black")
        if self.peers:
            self.draw_pointers()
        if self.pointer_note:
            area = self.screen.get_rect().inflate(-12, -8)
            note = self.label_font.render(self.pointer_note, True, "#ffe199", "#202126", wraplength=max(1, area.w))
            self.screen.blit(note, note.get_rect(bottomleft=area.bottomleft))
        if self.message:
            self.screen.blit(self.font.render(self.message, True, "white", "black"), (10, 10))
        self.toolbar.draw(self.screen, self.full)
        self.pg.display.flip()

    def draw_pointers(self) -> None:
        if self.overlay is None:
            self.overlay = CursorOverlay(self.pg, self.label_font)
        self.overlay.draw(self.screen, self.view, (self.width, self.height), self.peers)

    def paint_images(self) -> None:
        pg, images, (x, y, w, h) = self.pg, self.rfb.images, self.view
        if x > 0 or y > 0:
            self.screen.fill("black")
        with images.lock:
            size = images.surface.get_size()
            if size == (w, h):
                self.screen.blit(images.surface, (x, y))
                return
            # PyAV scales better and faster than pygame. It works on a copy, so that images keep arriving.
            frame = self.av.VideoFrame(*size, "bgr0")
            plane = frame.planes[0]
            pg.image.frombuffer(memoryview(plane), size, "BGRA", plane.line_size).blit(images.surface, (0, 0))
        plane = frame.reformat(width=w, height=h, format="rgb24", threads=2).planes[0]
        self.screen.blit(pg.image.frombuffer(memoryview(plane), (w, h), "RGB", plane.line_size), (x, y))

    # ── mouse and keyboard ──
    def motion(self, pos):
        bar = self.toolbar
        if self.buttons:  # an existing remote drag owns the gesture through mouse-up
            bar.pointer = None
        elif bar.move(pos, self.screen.get_size()):
            return bool(bar.drag)
        return self.point(pos)

    def point(self, pos) -> bool:
        """Tell the server where the mouse is. Returns whether the picture has to move with it."""
        before = self.view
        if not self.options.fit:
            self.lay_out(pos)
        x, y, w, h = self.view
        px = int((pos[0] - x) * self.width / w)
        py = int((pos[1] - y) * self.height / h)
        self.pos = (min(max(px, 0), self.width - 1), min(max(py, 0), self.height - 1))
        self.send_pointer(self.buttons)
        return self.view != before

    def send_pointer(self, buttons: int) -> None:
        if self.options.view_only or self.ending:
            return
        if self.options.independent_pointers or self.options.backend == "wolf":
            if self.pointer_session:
                self.pointer_session.send(*self.pos, buttons)
        else:
            self.rfb.pointer(*self.pos, buttons)

    def send_key(self, down: bool, sym: int) -> None:
        if self.options.view_only or self.ending:
            return
        if self.options.independent_pointers or self.options.backend == "wolf":
            if self.pointer_session:
                self.pointer_session.send_key(down, sym)
        else:
            self.rfb.key(down, sym)

    def on_input(self, e) -> None:
        pg = self.pg
        if e.type == pg.WINDOWFOCUSLOST:
            self.toolbar.cancel()
            self.shortcut_down = None
            self.release_keys()
            return
        if e.type == pg.WINDOWLEAVE:
            self.toolbar.pointer = None
            return
        if e.type == pg.KEYUP and self.shortcut_down == e.key:
            self.shortcut_down = None
            return
        if e.type == pg.KEYDOWN and (self.shortcut_down == e.key or
                matches_key(pg, e, self.toolbar.config["shortcut"])):
            if self.shortcut_down is None:
                self.shortcut_down = e.key
                self.toggle_fullscreen()
            return
        if e.type == pg.TEXTINPUT and self.shortcut_down is not None:
            return
        if e.type in (pg.MOUSEBUTTONDOWN, pg.MOUSEBUTTONUP, pg.MOUSEWHEEL) and not self.buttons and hasattr(self, "screen"):
            action = self.toolbar.mouse(e, self.screen.get_size())
            if action:
                self.redraw_controls = True
                if action == "fullscreen":
                    self.toggle_fullscreen()
                elif action == "minimize":
                    self.release_keys()
                    self.toolbar.cancel()
                    pg.display.iconify()
                return
        if self.options.view_only or self.ending:
            return
        elif self.options.independent_pointers and not (self.pointer_session and self.pointer_session.ready):
            return
        elif e.type == pg.MOUSEBUTTONDOWN and 1 <= e.button <= 3:
            if self.options.fit and not pg.Rect(self.view).collidepoint(e.pos):
                return
            self.buttons |= 1 << (e.button - 1)
            self.point(e.pos)
        elif e.type == pg.MOUSEBUTTONUP and 1 <= e.button <= 3:
            if not self.buttons & (1 << (e.button - 1)):
                return
            self.buttons &= ~(1 << (e.button - 1))
            self.point(e.pos)
        elif e.type == pg.MOUSEWHEEL:
            if hasattr(e, "mouse_x") and hasattr(e, "mouse_y"):
                self.point((e.mouse_x, e.mouse_y))
            elif pg.display.get_surface() and pg.mouse.get_focused():
                self.point(pg.mouse.get_pos())
            self.wheel(e.y, 8, 16)
            self.wheel(e.x, 64, 32)
        elif e.type == pg.KEYDOWN:
            self.on_key(e)
        elif e.type == pg.KEYUP:
            sym = self.down.pop(e.scancode, None)
            if sym is not None:
                self.send_key(False, sym)
        elif e.type == pg.TEXTINPUT:
            self.on_text(e.text)
        elif e.type == pg.WINDOWFOCUSGAINED:
            self.send_clipboard()

    def wheel(self, steps: int, positive: int, negative: int) -> None:
        bit = positive if steps > 0 else negative
        for _ in range(min(abs(steps), 10)):
            self.send_pointer(self.buttons | bit)
            self.send_pointer(self.buttons)

    def is_shortcut(self, mods: int) -> bool:
        """Ctrl or Alt pressed, but not AltGr (Windows sees it as Ctrl+Alt, Linux as a key of its own)."""
        pg = self.pg
        if mods & (pg.KMOD_RALT | pg.KMOD_MODE):
            return False
        return bool(mods & (pg.KMOD_CTRL | pg.KMOD_LALT | pg.KMOD_GUI))

    def on_key(self, e) -> None:
        pg = self.pg
        sym = SPECIAL_KEYS.get(pg.key.name(e.key))
        if sym is None and not e.mod & pg.KMOD_NUM:
            sym = KEYPAD_KEYS.get(pg.key.name(e.key))
        if sym is None:
            # Ordinary characters come from TEXTINPUT, already translated by the keyboard layout of
            # this computer. Only shortcuts (Ctrl+C...) are left here.
            if not self.is_shortcut(e.mod) or not 32 <= e.key < 0x110000:
                return
            ch = chr(e.key)
            sym = keysym_for(ch.upper() if e.mod & pg.KMOD_SHIFT else ch)
        self.down[e.scancode] = sym
        self.send_key(True, sym)

    def on_text(self, text: str) -> None:
        if self.is_shortcut(self.pg.key.get_mods()):
            return
        for code, sym in list(self.down.items()):
            if sym in (0xFFE3, 0xFFE4, 0xFFE9):     # Ctrl/Alt that come from AltGr
                self.send_key(False, sym)
                del self.down[code]
        if self.options.view_only or self.ending:
            return
        for ch in text:
            sym = keysym_for(ch)
            if self.options.independent_pointers or self.options.backend == "wolf":
                if self.pointer_session:
                    self.pointer_session.send_text(sym)
            else:
                self.send_key(True, sym)
                self.send_key(False, sym)

    def release_keys(self) -> None:
        if self.buttons:
            self.buttons = 0
            self.send_pointer(0)
        for sym in self.down.values():
            self.send_key(False, sym)
        self.down.clear()

    def send_clipboard(self) -> None:
        try:
            text = self.pg.scrap.get_text()
        except self.pg.error:
            return
        if text and text.replace("\r\n", "\n") != self.last_clip:
            self.last_clip = text.replace("\r\n", "\n")
            self.rfb.clipboard(text)


# pygame key names -> X11 codes used by VNC
SPECIAL_KEYS = {
    "backspace": 0xFF08, "tab": 0xFF09, "return": 0xFF0D, "escape": 0xFF1B,
    "pause": 0xFF13, "print screen": 0xFF61, "insert": 0xFF63,
    "delete": 0xFFFF, "home": 0xFF50, "end": 0xFF57, "page up": 0xFF55,
    "page down": 0xFF56, "left": 0xFF51, "up": 0xFF52, "right": 0xFF53,
    "down": 0xFF54, "menu": 0xFF67, "enter": 0xFF8D,
    "left shift": 0xFFE1, "right shift": 0xFFE2,
    "left ctrl": 0xFFE3, "right ctrl": 0xFFE4, "left alt": 0xFFE9,
    "left gui": 0xFFEB, "right gui": 0xFFEC, "left meta": 0xFFEB, "right meta": 0xFFEC,
    **{f"f{n}": 0xFFBD + n for n in range(1, 13)},
}
# Keypad with Num Lock off
KEYPAD_KEYS = {
    "[7]": 0xFF95, "[4]": 0xFF96, "[8]": 0xFF97, "[6]": 0xFF98, "[2]": 0xFF99,
    "[9]": 0xFF9A, "[3]": 0xFF9B, "[1]": 0xFF9C, "[5]": 0xFF9D, "[0]": 0xFF9E,
    "[.]": 0xFF9F,
}