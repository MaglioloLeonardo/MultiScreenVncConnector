"""A minimal VNC (RFB 3.8) server for tests, standard library only.

It listens on 127.0.0.1 only, shows one small coloured picture with a text on
it, and records everything the viewer asks for.

In a test:

    with FakeVncServer(password="test1234", name="fake-101") as server:
        start_viewer(port=server.port)
        client = server.wait_for_client(state="ready", timeout=10)
        assert client.security_type == VNC_AUTH
        print(client.encodings, client.shared)

From the command line:

    python fake_vnc_server.py --port 16001 --password test1234 --name fake-101
    python fake_vnc_server.py --port 16001 --password test1234 --mode reject
    python fake_vnc_server.py --port 16001 --no-auth --drop-after 5

Modes:
    ok      normal session
    reject  the password is always refused ("authentication failed")
    close   accept the TCP connection and close it at once (what an SSH tunnel
            does when nothing listens on the far side)
    stall   accept the TCP connection and never say anything
"""

from __future__ import annotations

import argparse
import os
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field

HOST = "127.0.0.1"
NONE_AUTH = 1
VNC_AUTH = 2
MODES = ("ok", "reject", "close", "stall")

ENCODING_NAMES = {
    0: "Raw", 1: "CopyRect", 2: "RRE", 4: "CoRRE", 5: "Hextile", 6: "Zlib",
    7: "Tight", 8: "ZlibHex", 16: "ZRLE", 21: "JPEG",
    -223: "DesktopSize", -224: "LastRect", -232: "PointerPos",
    -239: "Cursor (RichCursor)", -240: "XCursor", -307: "DesktopName",
    -308: "ExtendedDesktopSize", -312: "Fence", -313: "ContinuousUpdates",
}


def encoding_name(number: int) -> str:
    if number in ENCODING_NAMES:
        return ENCODING_NAMES[number]
    if -32 <= number <= -23:
        return f"JPEG quality {number + 32}"
    if -256 <= number <= -247:
        return f"compression level {number + 256}"
    return "unknown"


# --------------------------------------------------------------------------
# DES, needed by VNC authentication. Tables from FIPS 46-3, bits numbered
# from 1 at the left.

_IP = [58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4,
       62, 54, 46, 38, 30, 22, 14, 6, 64, 56, 48, 40, 32, 24, 16, 8,
       57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
       61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7]
_FP = [40, 8, 48, 16, 56, 24, 64, 32, 39, 7, 47, 15, 55, 23, 63, 31,
       38, 6, 46, 14, 54, 22, 62, 30, 37, 5, 45, 13, 53, 21, 61, 29,
       36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27,
       34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25]
_E = [32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11, 12, 13,
      12, 13, 14, 15, 16, 17, 16, 17, 18, 19, 20, 21, 20, 21, 22, 23, 24, 25,
      24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1]
_P = [16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10,
      2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25]
_PC1 = [57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18,
        10, 2, 59, 51, 43, 35, 27, 19, 11, 3, 60, 52, 44, 36,
        63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22,
        14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 28, 20, 12, 4]
_PC2 = [14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4,
        26, 8, 16, 7, 27, 20, 13, 2, 41, 52, 31, 37, 47, 55, 30, 40,
        51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32]
_SHIFTS = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
_SBOX = [
    [14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7,
     0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
     4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0,
     15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13],
    [15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10,
     3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5,
     0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15,
     13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9],
    [10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8,
     13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
     13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7,
     1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12],
    [7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15,
     13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
     10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4,
     3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14],
    [2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9,
     14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
     4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14,
     11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3],
    [12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11,
     10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
     9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6,
     4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13],
    [4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1,
     13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
     1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2,
     6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12],
    [13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7,
     1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
     7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8,
     2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11],
]


def _permute(value: int, width: int, table: list[int]) -> int:
    result = 0
    for position in table:
        result = (result << 1) | ((value >> (width - position)) & 1)
    return result


def _subkeys(key: bytes) -> list[int]:
    chosen = _permute(int.from_bytes(key, "big"), 64, _PC1)
    left, right = chosen >> 28, chosen & 0xFFFFFFF
    keys = []
    for shift in _SHIFTS:
        left = ((left << shift) | (left >> (28 - shift))) & 0xFFFFFFF
        right = ((right << shift) | (right >> (28 - shift))) & 0xFFFFFFF
        keys.append(_permute((left << 28) | right, 56, _PC2))
    return keys


def des_block(key: bytes, block: bytes, decrypt: bool = False) -> bytes:
    """Plain DES on one 8-byte block."""
    state = _permute(int.from_bytes(block, "big"), 64, _IP)
    left, right = state >> 32, state & 0xFFFFFFFF
    keys = _subkeys(key)
    for subkey in reversed(keys) if decrypt else keys:
        mixed = _permute(right, 32, _E) ^ subkey
        output = 0
        for index in range(8):
            six = (mixed >> (42 - 6 * index)) & 0x3F
            row = ((six >> 4) & 2) | (six & 1)
            output = (output << 4) | _SBOX[index][16 * row + ((six >> 1) & 15)]
        left, right = right, left ^ _permute(output, 32, _P)
    return _permute((right << 32) | left, 64, _FP).to_bytes(8, "big")


def vnc_key(password: str | bytes) -> bytes:
    """VNC cuts the password to 8 bytes and reverses the bits of each byte."""
    raw = password if isinstance(password, bytes) else password.encode("latin-1", "replace")
    raw = raw[:8].ljust(8, b"\0")
    return bytes(int(f"{byte:08b}"[::-1], 2) for byte in raw)


def vnc_response(password: str | bytes, challenge: bytes) -> bytes:
    key = vnc_key(password)
    return b"".join(des_block(key, challenge[i:i + 8]) for i in range(0, 16, 8))


# --------------------------------------------------------------------------
# The picture: a coloured background, a frame and the desktop name in big
# letters, so a window can be recognised at a glance.

_FONT = {
    "0": "0e11131519110e", "1": "040c040404040e", "2": "0e11010204081f",
    "3": "1f02040201110e", "4": "02060a121f0202", "5": "1f101e0101110e",
    "6": "0608101e11110e", "7": "1f010204080808", "8": "0e11110e11110e",
    "9": "0e11110f01020c", "A": "0e11111f111111", "B": "1e11111e11111e",
    "C": "0e11101010110e", "D": "1c12111111121c", "E": "1f10101e10101f",
    "F": "1f10101e101010", "G": "0e11101711110f", "H": "1111111f111111",
    "I": "0e04040404040e", "J": "0702020202120c", "K": "11121418141211",
    "L": "1010101010101f", "M": "111b1515111111", "N": "11111915131111",
    "O": "0e11111111110e", "P": "1e11111e101010", "Q": "0e11111115120d",
    "R": "1e11111e141211", "S": "0f10100e01011e", "T": "1f040404040404",
    "U": "1111111111110e", "V": "11111111110a04", "W": "1111111515150a",
    "X": "11110a040a1111", "Y": "1111110a040404", "Z": "1f01020408101f",
    "-": "0000001f000000", ":": "00040000000400", ".": "00000000000c0c",
}


def draw_picture(width: int, height: int, colour: tuple[int, int, int], text: str) -> list[int]:
    """Return width*height pixels as 0xRRGGBB integers."""
    back = (colour[0] << 16) | (colour[1] << 8) | colour[2]
    pixels = [back] * (width * height)

    def rectangle(x0: int, y0: int, x1: int, y1: int, value: int) -> None:
        for y in range(max(0, y0), min(height, y1)):
            for x in range(max(0, x0), min(width, x1)):
                pixels[y * width + x] = value

    for x0, y0, x1, y1 in ((0, 0, width, 8), (0, height - 8, width, height),
                           (0, 0, 8, height), (width - 8, 0, width, height)):
        rectangle(x0, y0, x1, y1, 0xFFFFFF)
    text = text.upper()[:20]
    scale = max(1, min((width - 40) // (6 * max(1, len(text))), (height - 40) // 7))
    left = (width - 6 * scale * len(text)) // 2
    top = (height - 7 * scale) // 2
    for index, character in enumerate(text):
        rows = bytes.fromhex(_FONT.get(character, "00000000000000"))
        for row, bits in enumerate(rows):
            for column in range(5):
                if bits & (16 >> column):
                    x = left + (6 * index + column) * scale
                    y = top + row * scale
                    rectangle(x, y, x + scale, y + scale, 0xFFFFFF)
    return pixels


@dataclass
class PixelFormat:
    bits: int = 32
    depth: int = 24
    big_endian: int = 0
    true_colour: int = 1
    red_max: int = 255
    green_max: int = 255
    blue_max: int = 255
    red_shift: int = 16
    green_shift: int = 8
    blue_shift: int = 0

    _LAYOUT = struct.Struct(">BBBBHHHBBB3x")

    def pack(self) -> bytes:
        return self._LAYOUT.pack(self.bits, self.depth, self.big_endian, self.true_colour,
                                 self.red_max, self.green_max, self.blue_max,
                                 self.red_shift, self.green_shift, self.blue_shift)

    @classmethod
    def unpack(cls, data: bytes) -> "PixelFormat":
        return cls(*cls._LAYOUT.unpack(data))

    def encode(self, pixels: list[int]) -> bytes:
        size = self.bits // 8
        order = "big" if self.big_endian else "little"
        cache: dict[int, bytes] = {}
        for value in set(pixels):
            red, green, blue = value >> 16, (value >> 8) & 255, value & 255
            number = ((red * self.red_max // 255) << self.red_shift
                      | (green * self.green_max // 255) << self.green_shift
                      | (blue * self.blue_max // 255) << self.blue_shift)
            cache[value] = (number & ((1 << self.bits) - 1)).to_bytes(size, order)
        return b"".join(cache[value] for value in pixels)


@dataclass
class ClientRecord:
    """What one viewer connection asked for."""

    number: int
    state: str = "connected"   # connected, authenticated, ready, closed
    client_version: str = ""
    security_type: int | None = None
    auth_ok: bool | None = None
    shared: bool | None = None
    encodings: list[int] = field(default_factory=list)
    pixel_format: PixelFormat | None = None
    update_requests: int = 0
    key_events: int = 0
    pointer_events: int = 0
    keys: list[tuple[int, int]] = field(default_factory=list)     # (pressed, keysym)
    pointer: tuple[int, int, int] = (0, 0, 0)                     # last one: buttons, x, y
    cut_text_lengths: list[int] = field(default_factory=list)
    end_reason: str = ""

    @property
    def encoding_names(self) -> list[str]:
        return [encoding_name(number) for number in self.encodings]


class _Closed(Exception):
    pass


class FakeVncServer:
    """RFB 3.8 server on 127.0.0.1. Use start()/stop() or a with block."""

    def __init__(self, port: int = 0, password: str | None = "test1234",
                 name: str = "fake-vnc", mode: str = "ok",
                 reject_reason: str = "Authentication failed",
                 security_types: tuple[int, ...] | None = None,
                 drop_after: float | None = None, hard_drop: bool = False,
                 size: tuple[int, int] = (480, 270),
                 colour: tuple[int, int, int] = (0x20, 0x60, 0xA0),
                 verbose: bool = False) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.port = port
        self.password = password
        self.name = name
        self.mode = mode
        self.reject_reason = reject_reason
        self.security_types = security_types or ((NONE_AUTH,) if password is None else (VNC_AUTH,))
        self.drop_after = drop_after
        self.hard_drop = hard_drop
        self.width, self.height = size
        self.colour = colour
        self.verbose = verbose
        self.log: list[str] = []
        self.clients: list[ClientRecord] = []
        self._pixels: list[int] = []
        self._sockets: dict[int, socket.socket] = {}
        self._changed = threading.Condition()
        self._listener: socket.socket | None = None
        self._started = time.monotonic()

    # -- life cycle --------------------------------------------------------

    def start(self) -> "FakeVncServer":
        self._pixels = draw_picture(self.width, self.height, self.colour, self.name)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # On Windows SO_REUSEADDR lets two programs share a port; this forbids it.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, self.port))
        listener.listen(8)
        self.port = listener.getsockname()[1]
        self._listener = listener
        self._note(f"listening on {HOST}:{self.port} mode={self.mode} name={self.name!r}")
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        self.drop_clients()

    def drop_clients(self, hard: bool = False) -> None:
        """Cut every session. hard=True sends a TCP reset instead of a close."""
        with self._changed:
            sockets = list(self._sockets.values())
        for connection in sockets:
            self._cut(connection, hard)

    def __enter__(self) -> "FakeVncServer":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    def wait_for_client(self, state: str = "ready", index: int = 0,
                        timeout: float = 10.0) -> ClientRecord:
        """Wait until connection number `index` reached `state` (or went past it)."""
        order = ["connected", "authenticated", "ready", "closed"]
        with self._changed:
            reached = self._changed.wait_for(
                lambda: len(self.clients) > index
                and order.index(self.clients[index].state) >= order.index(state), timeout)
            if not reached:
                raise TimeoutError(f"no client number {index} in state {state!r} after {timeout} s")
            return self.clients[index]

    # -- internals ---------------------------------------------------------

    def _note(self, text: str) -> None:
        line = f"{time.monotonic() - self._started:8.3f} {text}"
        self.log.append(line)
        if self.verbose:
            print(line, flush=True)

    def _set(self, record: ClientRecord, state: str) -> None:
        with self._changed:
            record.state = state
            self._changed.notify_all()

    @staticmethod
    def _cut(connection: socket.socket, hard: bool) -> None:
        try:
            if hard:
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
            else:
                connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        connection.close()

    def _accept_loop(self) -> None:
        listener = self._listener
        while listener is not None and self._listener is listener:
            try:
                connection, address = listener.accept()
            except OSError:
                return
            with self._changed:
                record = ClientRecord(number=len(self.clients))
                self.clients.append(record)
                self._sockets[record.number] = connection
                self._changed.notify_all()
            self._note(f"[{record.number}] connection from {address[0]}:{address[1]}")
            threading.Thread(target=self._serve, args=(connection, record), daemon=True).start()

    def _serve(self, connection: socket.socket, record: ClientRecord) -> None:
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self._session(connection, record)
        except _Closed:
            record.end_reason = record.end_reason or "viewer closed the connection"
        except OSError as error:
            record.end_reason = record.end_reason or f"socket error: {error}"
        finally:
            self._note(f"[{record.number}] end: {record.end_reason}")
            with self._changed:
                self._sockets.pop(record.number, None)
            self._cut(connection, False)
            self._set(record, "closed")

    @staticmethod
    def _read(connection: socket.socket, count: int) -> bytes:
        data = b""
        while len(data) < count:
            part = connection.recv(count - len(data))
            if not part:
                raise _Closed
            data += part
        return data

    def _session(self, connection: socket.socket, record: ClientRecord) -> None:
        tag = f"[{record.number}]"
        if self.mode == "close":
            record.end_reason = "closed at once (mode=close)"
            return
        if self.mode == "stall":
            while connection.recv(4096):
                pass
            raise _Closed

        connection.sendall(b"RFB 003.008\n")
        record.client_version = self._read(connection, 12).decode("latin-1").strip()
        self._note(f"{tag} viewer version {record.client_version!r}")
        connection.sendall(bytes([len(self.security_types), *self.security_types]))
        record.security_type = self._read(connection, 1)[0]
        self._note(f"{tag} offered security types {list(self.security_types)}, "
                   f"viewer chose {record.security_type}")
        if record.security_type == VNC_AUTH:
            if not self._check_password(connection, record):
                return
        elif record.security_type == NONE_AUTH:
            record.auth_ok = True
            connection.sendall(struct.pack(">I", 0))
        else:
            record.end_reason = f"security type {record.security_type} is not implemented here"
            return
        self._set(record, "authenticated")

        record.shared = bool(self._read(connection, 1)[0])
        self._note(f"{tag} shared flag {record.shared}")
        title = self.name.encode("utf-8")
        connection.sendall(struct.pack(">HH", self.width, self.height) + PixelFormat().pack()
                           + struct.pack(">I", len(title)) + title)
        self._message_loop(connection, record, tag)

    def _check_password(self, connection: socket.socket, record: ClientRecord) -> bool:
        challenge = os.urandom(16)
        connection.sendall(challenge)
        answer = self._read(connection, 16)
        matches = answer == vnc_response(self.password or "", challenge)
        record.auth_ok = matches and self.mode != "reject"
        self._note(f"[{record.number}] VNC password "
                   f"{'correct' if matches else 'wrong'}, answered "
                   f"{'OK' if record.auth_ok else 'failed'}")
        if record.auth_ok:
            connection.sendall(struct.pack(">I", 0))
            return True
        reason = self.reject_reason.encode("utf-8")
        connection.sendall(struct.pack(">II", 1, len(reason)) + reason)
        record.end_reason = "authentication failed"
        return False

    def _message_loop(self, connection: socket.socket, record: ClientRecord, tag: str) -> None:
        pixel_format = PixelFormat()
        while True:
            kind = self._read(connection, 1)[0]
            if kind == 0:                                   # SetPixelFormat
                pixel_format = PixelFormat.unpack(self._read(connection, 19)[3:])
                record.pixel_format = pixel_format
                self._note(f"{tag} SetPixelFormat {pixel_format}")
            elif kind == 2:                                 # SetEncodings
                count = struct.unpack(">xH", self._read(connection, 3))[0]
                record.encodings = list(struct.unpack(f">{count}i", self._read(connection, 4 * count)))
                self._note(f"{tag} SetEncodings " + ", ".join(
                    f"{n}={encoding_name(n)}" for n in record.encodings))
            elif kind == 3:                                 # FramebufferUpdateRequest
                incremental, x, y, w, h = struct.unpack(">BHHHH", self._read(connection, 9))
                record.update_requests += 1
                if not incremental:
                    self._note(f"{tag} full update request {w}x{h}+{x}+{y}, sent as Raw")
                    self._send_picture(connection, pixel_format)
                    if record.state != "ready":
                        self._set(record, "ready")
                        self._note(f"{tag} session ready")
                        self._arm_drop(connection, record)
                # Nothing ever changes, so incremental requests stay unanswered.
            elif kind == 4:                                 # KeyEvent
                record.keys.append(struct.unpack(">Bxxi", self._read(connection, 7)))
                record.key_events += 1
            elif kind == 5:                                 # PointerEvent
                record.pointer = struct.unpack(">BHH", self._read(connection, 5))
                record.pointer_events += 1
            elif kind == 6:                                 # ClientCutText
                length = struct.unpack(">3xi", self._read(connection, 7))[0]
                self._read(connection, abs(length))
                # Only the length is kept: this is the user's real clipboard.
                record.cut_text_lengths.append(length)
                self._note(f"{tag} clipboard text received, {length} bytes (not recorded)")
            else:
                record.end_reason = f"unknown message type {kind}"
                return

    def _arm_drop(self, connection: socket.socket, record: ClientRecord) -> None:
        if self.drop_after is None:
            return

        def drop() -> None:
            record.end_reason = record.end_reason or "dropped by the server"
            self._cut(connection, self.hard_drop)

        timer = threading.Timer(self.drop_after, drop)
        timer.daemon = True
        timer.start()

    def _send_picture(self, connection: socket.socket, pixel_format: PixelFormat) -> None:
        header = struct.pack(">BxH", 0, 1)
        rectangle = struct.pack(">HHHHi", 0, 0, self.width, self.height, 0)
        connection.sendall(header + rectangle + pixel_format.encode(self._pixels))


def _colour(text: str) -> tuple[int, int, int]:
    raw = bytes.fromhex(text.lstrip("#"))
    if len(raw) != 3:
        raise argparse.ArgumentTypeError("use RRGGBB")
    return raw[0], raw[1], raw[2]


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake VNC server on 127.0.0.1, for tests.")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free port")
    parser.add_argument("--password", default="test1234")
    parser.add_argument("--no-auth", action="store_true", help='offer security type "None"')
    parser.add_argument("--name", default="fake-vnc", help="desktop name")
    parser.add_argument("--mode", choices=MODES, default="ok")
    parser.add_argument("--reason", default="Authentication failed", help="text sent by --mode reject")
    parser.add_argument("--drop-after", type=float, help="seconds until the session is cut")
    parser.add_argument("--hard-drop", action="store_true", help="cut with a TCP reset")
    parser.add_argument("--colour", type=_colour, default=(0x20, 0x60, 0xA0), help="RRGGBB")
    options = parser.parse_args(arguments)
    server = FakeVncServer(port=options.port, password=None if options.no_auth else options.password,
                           name=options.name, mode=options.mode, reject_reason=options.reason,
                           drop_after=options.drop_after, hard_drop=options.hard_drop,
                           colour=options.colour, verbose=True)
    with server:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
