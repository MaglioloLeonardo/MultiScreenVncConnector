"""Tests of the images received without compression. They need PyAV and pygame-ce, but no screen."""
import io
import os
import random
import struct
import sys
import threading
import time
import unittest
import zlib
from pathlib import Path

os.environ.update(SDL_VIDEODRIVER="dummy", PYGAME_HIDE_SUPPORT_PROMPT="1")
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import pygame                                                       # noqa: E402
from fake_vnc_server import FakeVncServer                           # noqa: E402
from rfb_images import (COPY_RECT, CURSOR, DESKTOP_SIZE, LAST_RECT, RAW, TIGHT, ZRLE, Images,       # noqa: E402
                        setup_messages)
from video_window import VideoError, VideoOptions, VideoWindow      # noqa: E402

SIZE = 200, 150


class Pixels:
    """A small picture as a list of (r, g, b), one per pixel."""

    def __init__(self, w, h, color):
        self.w, self.h = w, h
        self.list = [color(x, y) for y in range(h) for x in range(w)]

    def bytes(self):
        return b"".join(map(bytes, self.list))

    def colors(self):
        return sorted(set(self.list))


def noise(w, h, count, seed=1):
    """`count` colors at random, or all different when it is 0."""
    r = random.Random(seed)
    some = [tuple(r.randrange(256) for _ in range(3)) for _ in range(count)]
    return Pixels(w, h, lambda x, y: r.choice(some) if some else tuple(r.randrange(256) for _ in range(3)))


def bands(w, h, count, seed=1):
    """Long runs of the same color, longer than 255 and 510 pixels too."""
    some, r = noise(count, 1, count, seed).colors(), random.Random(seed)
    order = []
    while len(order) < w * h:
        order += [r.choice(some)] * r.choice((1, 2, 40, 255, 256, 257, 600))
    return Pixels(w, h, lambda x, y: order[y * w + x])


def packed(rows, bits):
    """Numbers packed in bytes, each row starting on a new byte."""
    out = bytearray()
    for row in rows:
        text = "".join(f"{n:0{bits}b}" for n in row)
        text += "0" * (-len(text) % 8)
        out += int(text, 2).to_bytes(len(text) // 8, "big")
    return bytes(out)


class Encoder:
    """The other side of the protocol: what a VNC server sends."""

    def __init__(self):
        self.streams = [zlib.compressobj() for _ in range(4)]
        self.zrle_stream = zlib.compressobj()

    @staticmethod
    def flushed(stream, data):
        return stream.compress(data) + stream.flush(zlib.Z_SYNC_FLUSH)

    @staticmethod
    def length(n):
        if n < 128:
            return bytes((n,))
        if n < 16384:
            return bytes((n & 127 | 128, n >> 7))
        return bytes((n & 127 | 128, n >> 7 & 127 | 128, n >> 14))

    def basic(self, data, stream, method=None, extra=b"", reset=False):
        control = stream << 4
        if reset:
            self.streams[stream] = zlib.compressobj()
            control |= 1 << stream
        head = bytes((control,)) if method is None else bytes((control | 0x40, method)) + extra
        if len(data) < 12:
            return head + data
        data = self.flushed(self.streams[stream], data)
        return head + self.length(len(data)) + data

    def copy(self, p, **more):
        return self.basic(p.bytes(), 0, **more)

    def palette(self, p, **more):
        colors = p.colors()
        numbers = [colors.index(c) for c in p.list]
        rows = [numbers[i:i + p.w] for i in range(0, len(numbers), p.w)]
        data = packed(rows, 1) if len(colors) == 2 else bytes(numbers)
        return self.basic(data, 1 if len(colors) == 2 else 2, 1,
                          bytes((len(colors) - 1,)) + b"".join(map(bytes, colors)), **more)

    def gradient(self, p, **more):
        data, get = bytearray(), lambda x, y, c: p.list[y * p.w + x][c] if x >= 0 and y >= 0 else 0
        for y in range(p.h):
            for x in range(p.w):
                for c in range(3):
                    guess = get(x - 1, y, c) + get(x, y - 1, c) - get(x - 1, y - 1, c)
                    data.append(get(x, y, c) - min(max(guess, 0), 255) & 255)
        return self.basic(bytes(data), 3, 2, **more)

    def zrle(self, p, tile):
        """`tile(w, h, colors)` encodes one tile of 64x64 pixels or less."""
        data = b"".join(tile(min(64, p.w - x), min(64, p.h - y),
                             [p.list[(y + j) * p.w + x + i] for j in range(min(64, p.h - y))
                              for i in range(min(64, p.w - x))])
                        for y in range(0, p.h, 64) for x in range(0, p.w, 64))
        data = self.flushed(self.zrle_stream, data)
        return struct.pack("!I", len(data)) + data


def raw_tile(w, h, pixels):
    return b"\0" + b"".join(map(bytes, pixels))


def packed_tile(w, h, pixels):
    colors = sorted(set(pixels))
    if len(colors) == 1:
        return b"\1" + bytes(colors[0])
    bits = 1 if len(colors) == 2 else 2 if len(colors) <= 4 else 4
    numbers = [colors.index(c) for c in pixels]
    return bytes((len(colors),)) + b"".join(map(bytes, colors)) + packed(
        [numbers[i:i + w] for i in range(0, w * h, w)], bits)


def runs_of(pixels):
    start = 0
    for i in range(1, len(pixels) + 1):
        if i == len(pixels) or pixels[i] != pixels[start]:
            yield pixels[start], i - start
            start = i


def run_length(n):
    return b"\xff" * ((n - 1) // 255) + bytes(((n - 1) % 255,))


def rle_tile(w, h, pixels):
    return b"\x80" + b"".join(bytes(color) + run_length(n) for color, n in runs_of(pixels))


def palette_rle_tile(w, h, pixels):
    colors = sorted(set(pixels))
    if len(colors) == 1:
        return packed_tile(w, h, pixels)
    out = bytes((128 + len(colors),)) + b"".join(map(bytes, colors))
    for color, n in runs_of(pixels):
        i = colors.index(color)
        out += bytes((i,)) if n == 1 else bytes((i | 128,)) + run_length(n)
    return out


def jpeg(p, quality=95):
    out = io.BytesIO()
    pygame.image.save(pygame.image.frombuffer(p.bytes(), (p.w, p.h), "RGB"), out, "x.jpg")
    return b"\x90" + Encoder.length(len(out.getvalue())) + out.getvalue()


def update(*rects):
    """The message, without its first byte. Each rectangle is (x, y, w, h, encoding, data)."""
    return struct.pack("!xH", len(rects)) + b"".join(
        struct.pack("!4Hi", *rect[:5]) + rect[5] for rect in rects)


def reader(data):
    source = io.BytesIO(data)

    def read(n):
        part = source.read(n)
        if len(part) < n:
            raise EOFError("connection closed by the VNC server")
        return part
    read.left = lambda: len(data) - source.tell()
    return read


class Decoder(unittest.TestCase):
    def show(self, *messages, size=SIZE):
        read = reader(b"".join(messages))
        images = Images(read, *size)
        for _ in messages:
            images.update()
        self.assertEqual(read.left(), 0)            # everything was used, nothing more
        return images

    def part(self, images, x, y, w, h):
        return pygame.image.tobytes(images.surface.subsurface((x, y, w, h)), "RGB")

    def check(self, encoding, *cases):
        """Each case (pixels, data) goes in an update of its own, on the same connection."""
        read = reader(b"".join(update((7, 5, p.w, p.h, encoding, data)) for p, data in cases))
        images = Images(read, *SIZE)
        for p, _ in cases:
            images.update()
            self.assertEqual(self.part(images, 7, 5, p.w, p.h), p.bytes())
            self.assertEqual(self.part(images, 0, 0, 7, SIZE[1]), bytes(7 * SIZE[1] * 3))   # untouched
        self.assertEqual(read.left(), 0)

    def test_raw(self):
        p = noise(31, 20, 0)
        self.check(RAW, (p, b"".join(bytes(c) + b"\x55" for c in p.list)))

    def test_tight_plain(self):
        e = Encoder()
        self.check(TIGHT, *((p, e.copy(p)) for p in (noise(180, 140, 0), noise(3, 1, 0), noise(2, 2, 0),
                                                      noise(150, 3, 5))))

    def test_tight_palette(self):
        e = Encoder()
        self.check(TIGHT, *((p, e.palette(p)) for p in (
            noise(65, 40, 2), noise(8, 8, 2), noise(3, 2, 2, 5), noise(180, 140, 256), noise(64, 9, 3), noise(3, 3, 3))))

    def test_tight_gradient(self):
        e = Encoder()
        smooth = Pixels(90, 60, lambda x, y: (x * 2, y * 4, (x + y) % 256))
        self.check(TIGHT, *((p, e.gradient(p)) for p in (smooth, noise(40, 30, 0), noise(3, 1, 0))))

    def test_tight_streams_go_on_until_they_are_reset(self):
        e, p, q = Encoder(), noise(50, 40, 0, 1), noise(50, 40, 2, 2)
        self.check(TIGHT, (p, e.copy(p)), (q, e.palette(q)), (p, e.copy(p)), (p, e.copy(p, reset=True)),
                   (q, e.palette(q, reset=True)), (q, e.palette(q)), (p, e.copy(p)))

    def test_tight_fill_and_jpeg(self):
        p = Pixels(20, 10, lambda x, y: (10, 200, 30))
        self.check(TIGHT, (p, b"\x80\x0a\xc8\x1e"))
        smooth = Pixels(120, 80, lambda x, y: (x * 2, y * 3, 128))
        got = self.part(self.show(update((3, 4, 120, 80, TIGHT, jpeg(smooth)))), 3, 4, 120, 80)
        self.assertLess(max(abs(a - b) for a, b in zip(got, smooth.bytes())), 20)

    def test_zrle(self):
        e = Encoder()
        self.check(ZRLE, *((p, e.zrle(p, tile)) for p, tile in (
            (noise(130, 70, 0), raw_tile), (noise(130, 70, 2), packed_tile), (noise(67, 65, 4), packed_tile),
            (noise(131, 66, 16), packed_tile), (noise(64, 64, 1), packed_tile), (bands(190, 140, 9), rle_tile),
            (noise(20, 20, 0), rle_tile), (bands(190, 140, 20), palette_rle_tile), (noise(70, 70, 127), palette_rle_tile))))

    def test_copy_over_itself(self):
        p = noise(100, 80, 0)
        first = update((0, 0, 100, 80, RAW, b"".join(bytes(c) + b"\0" for c in p.list)))
        for (sx, sy), (x, y) in (((0, 10), (0, 0)), ((0, 0), (0, 10)), ((0, 0), (9, 0)), ((9, 3), (0, 0)), ((5, 0), (0, 7))):
            images = self.show(first, update((x, y, 60, 50, COPY_RECT, struct.pack("!HH", sx, sy))))
            want = b"".join(bytes(p.list[(sy + j) * 100 + sx + i]) for j in range(50) for i in range(60))
            self.assertEqual(self.part(images, x, y, 60, 50), want)

    def test_remote_cursor_kept_in_server_images(self):
        def encodings(remote):
            raw = setup_messages(6, 6, show_remote_cursor=remote)
            count = struct.unpack_from("!H", raw, 22)[0]
            return struct.unpack_from(f"!{count}i", raw, 24)
        self.assertIn(CURSOR, encodings(False))
        self.assertEqual(encodings(True), tuple(e for e in encodings(False) if e != CURSOR))

    def test_cursor(self):
        pixels = b"".join(bytes((i, 2 * i, 3 * i, 0)) for i in range(20))
        shape = pixels + bytes((0b11110000, 0b10000000, 0b10101010, 0))
        images = self.show(update((3, 1, 10, 2, CURSOR, shape)))
        surface, spot = images.cursor
        self.assertEqual((surface.get_size(), spot), ((10, 2), (3, 1)))
        self.assertEqual([surface.get_at((x, 0))[3] for x in range(10)], [255] * 4 + [0] * 4 + [255, 0])
        self.assertEqual(surface.get_at((2, 1)), (12, 24, 36, 255))
        self.assertIsNone(self.show(update((0, 0, 0, 0, CURSOR, b""))).cursor[0])
        self.assertIsNone(self.show(update((0, 0, 8, 1, CURSOR, bytes(33)))).cursor[0])

    def test_new_size_and_last_rectangle(self):
        red = b"\x80\xff\0\0"
        message = struct.pack("!xH", 0xFFFF) + b"".join(struct.pack("!4Hi", *r) + data for r, data in (
            ((0, 0, 300, 20, DESKTOP_SIZE), b""), ((250, 0, 50, 20, TIGHT), red), ((0, 0, 0, 0, LAST_RECT), b"")))
        images = self.show(message)
        self.assertEqual((images.width, images.height, images.surface.get_size()), (300, 20, (300, 20)))
        self.assertEqual(images.surface.get_at((299, 19))[:3], (255, 0, 0))

    def test_what_makes_no_sense_is_refused(self):
        far = 0, 0, 10, 10
        for name, rect in {
            "outside": (195, 0, 10, 10, RAW, b""), "copy from outside": (*far, COPY_RECT, struct.pack("!HH", 195, 0)),
            "encoding": (*far, 5, b""), "tight kind": (*far, TIGHT, b"\xa0"), "tight filter": (*far, TIGHT, b"\x40\x07"),
            "not zlib": (*far, TIGHT, b"\0\x05hello"), "too short": (*far, TIGHT, Encoder().copy(noise(9, 9, 0))),
            "too long": (*far, TIGHT, Encoder().copy(noise(10, 11, 0))), "not a JPEG": (*far, TIGHT, b"\x90\x05hello"),
            "JPEG size": (*far, TIGHT, jpeg(noise(11, 10, 0))), "huge ZRLE": (*far, ZRLE, b"\xff\xff\xff\xff"),
            "huge cursor": (0, 0, 60000, 60000, CURSOR, b""), "no size": (0, 0, 0, 9, DESKTOP_SIZE, b""),
            "ZRLE tile": (*far, ZRLE, Encoder().zrle(noise(10, 10, 0), lambda *_: b"\x7f")),
            "ZRLE run": (*far, ZRLE, Encoder().zrle(noise(10, 10, 0), lambda *_: b"\x80\1\2\3\xff\xff\xff\0")),
            "ZRLE short": (*far, ZRLE, Encoder().zrle(noise(10, 10, 0), lambda *_: b"\x80\1\2\3")),
        }.items():
            with self.subTest(name), self.assertRaisesRegex(VideoError, "cannot be read"):
                self.show(update(rect))

    def test_spoiled_data_never_hangs_or_fails_in_other_ways(self):
        """Any cut and any wrong byte: either a picture, or one of the two errors that are expected."""
        e = Encoder()
        rects = [(0, 0, p.w, p.h, encoding, encode(p)) for encoding, p, encode in (
            (TIGHT, noise(60, 30, 0), e.copy), (TIGHT, noise(60, 30, 2), e.palette), (TIGHT, noise(60, 30, 40), e.palette),
            (TIGHT, noise(40, 20, 0), e.gradient), (TIGHT, noise(60, 30, 9), jpeg),
            (ZRLE, noise(70, 30, 9), lambda p: e.zrle(p, packed_tile)), (ZRLE, bands(70, 70, 9), lambda p: e.zrle(p, rle_tile)),
            (ZRLE, bands(70, 70, 9), lambda p: e.zrle(p, palette_rle_tile)))]
        rects.append((1, 1, 16, 16, CURSOR, bytes(16 * 16 * 4 + 32)))
        good, r, results = update(*rects), random.Random(7), {}
        started = time.monotonic()
        for i in range(1500):
            data = bytearray(good)
            if i % 3 == 0:
                del data[r.randrange(len(data)):]
            else:
                for _ in range(r.choice((1, 1, 5))):
                    data[r.randrange(len(data))] = r.randrange(256)
            try:
                Images(reader(bytes(data)), *SIZE).update()
                result = "read"
            except (VideoError, EOFError) as exc:
                result = type(exc).__name__
            results[result] = results.get(result, 0) + 1
        self.assertEqual(set(results), {"read", "VideoError", "EOFError"})
        self.assertLess(time.monotonic() - started, 60)


class Session(unittest.TestCase):
    """The window with a VNC server, on SDL's dummy screen."""

    def run_window(self, server, act, **options):
        """Open the window, wait for the picture, call act(window) in another thread, then close it."""
        window, problems = VideoWindow(VideoOptions(102, server.port, "test1234", images=(6, 6), **options), 0, None), []
        window.toolbar.config["enabled"] = False  # These tests compare every pixel with the server.

        def other():
            try:
                end = time.monotonic() + 10
                while window.message or window.wake is None:
                    if time.monotonic() > end:
                        raise TimeoutError("no picture")
                    time.sleep(0.02)
                time.sleep(0.2)
                act(window)
            except Exception as exc:
                problems.append(exc)
            if pygame.display.get_init():       # the test may have closed it already
                pygame.event.post(pygame.event.Event(pygame.QUIT))
        thread = threading.Thread(target=other)
        thread.start()
        try:
            window.run()
        finally:
            thread.join()
        if problems:
            raise problems[0]

    def test_picture_and_messages(self):
        def act(window):
            self.assertEqual(pygame.display.get_caption()[0], "Display :102 Office - 480x270")
            client = server.clients[0]
            self.assertEqual(client.encodings, [7, 16, 1, 0, -239, -223, -224, -250, -26])
            self.assertEqual((client.pixel_format.red_shift, client.pixel_format.blue_shift), (0, 16))
            self.assertEqual(client.update_requests, 2)         # the first, then only what changes
            want = b"".join(value.to_bytes(3, "big") for value in server._pixels)
            self.assertEqual(pygame.image.tobytes(window.rfb.images.surface, "RGB"), want)
            self.assertEqual(pygame.image.tobytes(window.screen, "RGB"), want)
        with FakeVncServer(name="fake-102") as server:
            self.run_window(server, act, name="Office")

    def test_fit_shrinks_and_full_size_follows_the_mouse(self):
        def fit(window):
            w, h = window.screen.get_size()
            self.assertLess(w, 1200)
            self.assertAlmostEqual(w / h, 1200 / 800, delta=0.01)
            self.assertEqual(window.screen.get_at((w // 2, 2))[:3], (255, 255, 255))

        def full(window):
            w, h = window.screen.get_size()
            self.assertEqual((w, h), (int(1024 * 0.95), int(768 * 0.88)))       # the dummy screen is 1024x768
            for mouse, there in (((0, 0), (0, 0)), ((w - 1, h - 1), (1199, 799)), ((w - 1, 0), (1199, 0))):
                window.point(mouse)
                self.assertEqual(window.pos, there)
                self.assertEqual(window.view, (w - 1200 if mouse[0] else 0, h - 800 if mouse[1] else 0, 1200, 800))
        with FakeVncServer(size=(1200, 800)) as server:
            self.run_window(server, fit)
            self.run_window(server, full, fit=False)

    def test_spoiled_image_ends_with_an_error(self):
        class Broken(FakeVncServer):
            def _send_picture(self, connection, pixel_format):
                connection.sendall(b"\0" + update((0, 0, 9, 9, TIGHT, b"\xf0")))
        with Broken() as server, self.assertRaisesRegex(VideoError, "cannot be read"):
            self.run_window(server, lambda window: None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
