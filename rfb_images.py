"""The picture of a VNC display, made from the images its server sends. Used when compression is off.

`Images` reads the updates from the connection and keeps the picture on one pygame surface.
"""
from __future__ import annotations

import io
import struct
import threading
import zlib

import pygame

from video_window import VideoError

RAW, COPY_RECT, TIGHT, ZRLE = 0, 1, 7, 16
DESKTOP_SIZE, LAST_RECT, CURSOR = -223, -224, -239      # not images: extra information
LARGEST_CURSOR = 512

# 32 bits per pixel, with the bytes in the order red, green, blue, unused. Tight and ZRLE then leave
# the unused byte out, and pygame takes both forms as they are ("RGBX" and "RGB"): nothing to convert.
PIXEL_FORMAT = struct.pack("!4x4B3H3B3x", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16)

# What each byte becomes when its pixels take 1, 2 or 4 bits: one byte per pixel.
UNPACKED = {bits: [bytes(byte >> shift & (1 << bits) - 1 for shift in range(8 - bits, -1, -bits))
                   for byte in range(256)] for bits in (1, 2, 4)}


def setup_messages(compression: int, jpeg: int, show_remote_cursor: bool = False) -> bytes:
    """What to tell the server at the start. The levels go from 0 to 9: most compressed, best JPEG."""
    encodings = (TIGHT, ZRLE, COPY_RECT, RAW, CURSOR, DESKTOP_SIZE, LAST_RECT, compression - 256, jpeg - 32)
    if show_remote_cursor:
        # Without the cursor pseudo-encoding the server draws it in the framebuffer.
        encodings = tuple(code for code in encodings if code != CURSOR)
    return PIXEL_FORMAT + struct.pack(f"!BxH{len(encodings)}i", 2, len(encodings), *encodings)


def inflate(stream, data: bytes, size: int) -> bytes:
    """Decompress exactly `size` bytes. One more is allowed, so that zlib uses up all of `data`."""
    out = stream.decompress(data, size + 1)
    if len(out) != size:
        raise ValueError(f"{len(out)} bytes instead of {size}")
    return out


def unpack(data: bytes, bits: int) -> bytes:
    return b"".join(map(UNPACKED[bits].__getitem__, data))


def colors(data: bytes) -> list[tuple]:
    return [tuple(data[i:i + 3]) for i in range(0, len(data), 3)]


def undo_gradient(data: bytes, w: int, h: int) -> bytes:
    """Each value was sent as the difference from a guess based on its neighbors."""
    row = w * 3
    above, out = bytes(row + 3), bytearray()        # with one black pixel on the left
    for start in range(0, row * h, row):
        line = bytearray(3)
        for i, delta in enumerate(data[start:start + row]):
            guess = line[i] + above[i + 3] - above[i]
            line.append(delta + min(max(guess, 0), 255) & 255)
        out += line[3:]
        above = line
    return bytes(out)


class Images:
    """`read(n)` returns the next n bytes of the connection."""

    def __init__(self, read, width: int, height: int):
        self.read = read
        self.lock = threading.Lock()    # held while `surface` changes, and by whoever paints it
        self.cursor = None              # (surface or None if hidden, hot spot) once the server sends it
        self.tight = [zlib.decompressobj() for _ in range(4)]
        self.zrle = zlib.decompressobj()
        self.resize(width, height)

    def resize(self, width: int, height: int) -> None:
        # The usual format of a screen: painting it is then a plain copy.
        surface = pygame.Surface((width, height), 0, 32, (0xFF0000, 0xFF00, 0xFF, 0))
        with self.lock:
            self.surface, self.width, self.height = surface, width, height

    def update(self) -> None:
        """Read one update, after the byte that announces it, and apply it to the surface."""
        try:
            for _ in range(struct.unpack("!xH", self.read(3))[0]):
                *area, encoding = struct.unpack("!4Hi", self.read(12))
                if encoding == LAST_RECT:
                    break
                self.rectangle(*area, encoding)
        except (ValueError, IndexError, zlib.error, pygame.error) as exc:
            raise VideoError(f"The VNC server sent an image that cannot be read.\n\n{exc}") from exc

    def rectangle(self, x: int, y: int, w: int, h: int, encoding: int) -> None:
        if encoding == CURSOR:
            self.read_cursor(x, y, w, h)
        elif encoding == DESKTOP_SIZE:
            if not w * h:
                raise ValueError("display without a size")
            self.resize(w, h)
        elif x + w > self.width or y + h > self.height:
            raise ValueError("image outside the display")
        elif encoding == RAW:
            self.put(self.read(w * h * 4), "RGBX", x, y, w, h)
        elif encoding == COPY_RECT:
            sx, sy = struct.unpack("!HH", self.read(4))
            if sx + w > self.width or sy + h > self.height:
                raise ValueError("copy from outside the display")
            with self.lock:
                self.surface.blit(self.surface, (x, y), (sx, sy, w, h))
        elif encoding == TIGHT:
            self.read_tight(x, y, w, h)
        elif encoding == ZRLE:
            self.read_zrle(x, y, w, h)
        else:
            raise ValueError(f"unknown encoding {encoding}")

    # ── onto the surface ──
    def put(self, data: bytes, kind: str, x: int, y: int, w: int, h: int, palette=None, row: int = 0) -> None:
        """Draw pixels. `row` is their number in a row of data, when it is more than w."""
        if w and h:
            image = pygame.image.frombuffer(data, (row or w, h), kind)
            if palette:
                image.set_palette(palette)
            with self.lock:
                self.surface.blit(image, (x, y), (0, 0, w, h))

    def fill(self, color: bytes, x: int, y: int, w: int, h: int) -> None:
        with self.lock:
            self.surface.fill(tuple(color), (x, y, w, h))

    # ── cursor ──
    def read_cursor(self, x: int, y: int, w: int, h: int) -> None:
        if max(w, h) > LARGEST_CURSOR:
            raise ValueError("cursor too large")
        pixels, row = bytearray(self.read(w * h * 4)), (w + 7) // 8
        mask = unpack(self.read(row * h), 1).replace(b"\1", b"\xff")
        pixels[3::4] = b"".join(mask[i * row * 8:i * row * 8 + w] for i in range(h))    # opacity
        visible = any(pixels[3::4])
        self.cursor = pygame.image.frombuffer(bytes(pixels), (w, h), "RGBA") if visible else None, (x, y)

    # ── Tight ──
    def length(self) -> int:
        """7 bits per byte, the lowest first, at most 3 bytes."""
        value = 0
        for shift in (0, 7, 14):
            byte = self.read(1)[0]
            value |= (byte if shift == 14 else byte & 127) << shift
            if byte < 128:
                break
        return value

    def read_tight(self, x: int, y: int, w: int, h: int) -> None:
        control = self.read(1)[0]
        for i in range(4):
            if control >> i & 1:
                self.tight[i] = zlib.decompressobj()
        kind = control >> 4
        if kind == 8:
            self.fill(self.read(3), x, y, w, h)
        elif kind == 9:
            image = pygame.image.load(io.BytesIO(self.read(self.length())), "image.jpg")
            if image.get_size() != (w, h):
                raise ValueError("JPEG of the wrong size")
            with self.lock:
                self.surface.blit(image, (x, y))
        elif kind > 9:
            raise ValueError(f"unknown Tight compression {kind}")
        else:
            self.read_basic(self.tight[kind & 3], self.read(1)[0] if kind & 4 else 0, x, y, w, h)

    def read_basic(self, stream, method: int, x: int, y: int, w: int, h: int) -> None:
        size, palette = w * h * 3, None
        if method == 1:
            palette = colors(self.read(3 * (self.read(1)[0] + 1)))
            size = (w + 7) // 8 * h if len(palette) == 2 else w * h
        elif method not in (0, 2):
            raise ValueError(f"unknown Tight filter {method}")
        data = self.read(size) if size < 12 else inflate(stream, self.read(self.length()), size)
        if not palette:
            self.put(undo_gradient(data, w, h) if method == 2 else data, "RGB", x, y, w, h)
        elif len(palette) == 2:
            self.put(unpack(data, 1), "P", x, y, w, h, palette, (w + 7) // 8 * 8)
        else:
            self.put(data, "P", x, y, w, h, palette)

    # ── ZRLE ──
    def read_zrle(self, x: int, y: int, w: int, h: int) -> None:
        """Tiles of 64x64 pixels, compressed all together."""
        size, = struct.unpack("!I", self.read(4))
        most = w * h * 4 + ((w + 63) // 64) * ((h + 63) // 64) * 400       # colors and lengths included
        if size > most + 1000:
            raise ValueError(f"{size} bytes for an image of {w}x{h}")
        data, at = self.zrle.decompress(self.read(size), most), 0
        for ty in range(y, y + h, 64):
            for tx in range(x, x + w, 64):
                at = self.read_tile(data, at, tx, ty, min(64, x + w - tx), min(64, y + h - ty))
        if at != len(data):
            raise ValueError("wrong ZRLE length")

    def read_tile(self, data: bytes, at: int, x: int, y: int, w: int, h: int) -> int:
        """Draw the tile that starts at data[at] and return where the next one starts."""
        kind = data[at]
        at += 1
        count = kind & 127                  # how many colors
        if kind == 0:
            end = at + w * h * 3
            self.put(data[at:end], "RGB", x, y, w, h)
            return end
        palette, at = data[at:at + 3 * count], at + 3 * count
        if kind == 1:
            self.fill(palette, x, y, w, h)
        elif kind <= 16:
            bits = 1 if count == 2 else 2 if count <= 4 else 4
            row = (w * bits + 7) // 8
            end = at + row * h
            self.put(unpack(data[at:end], bits), "P", x, y, w, h, colors(palette), row * 8 // bits)
            return end
        elif kind == 128:
            pixels, at = self.runs(data, at, w * h, 3)
            self.put(pixels, "RGB", x, y, w, h)
        elif kind >= 130:
            pixels, at = self.runs(data, at, w * h, 1)
            self.put(pixels, "P", x, y, w, h, colors(palette))
        else:
            raise ValueError(f"unknown ZRLE tile {kind}")
        return at

    @staticmethod
    def runs(data: bytes, at: int, count: int, size: int) -> tuple[bytes, int]:
        """`count` pixels of `size` bytes, each followed by how many times it is repeated.

        With a palette (size 1) only the numbers above 127 are followed by a length."""
        out = []
        while count > 0:
            pixel, at, run = data[at:at + size], at + size, 1
            if size == 1:
                number = pixel[0]
                if number < 128:
                    out.append(pixel)
                    count -= 1
                    continue
                pixel = bytes((number & 127,))
            while data[at] == 255:
                run, at = run + 255, at + 1
            run, at = run + data[at], at + 1
            out.append(pixel * run)
            count -= run
        if count:
            raise ValueError("ZRLE run past the end of its tile")
        return b"".join(out), at
