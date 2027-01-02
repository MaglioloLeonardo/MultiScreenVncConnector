"""A minimal but real SSH-2 server for tests. Standard library only, 127.0.0.1 only.

It speaks enough of RFC 4251-4254 for PuTTY's plink (and OpenSSH's ssh) to log in and
forward ports:

* key exchange   curve25519-sha256, with rekeying and the "strict kex" extension
* host key       ssh-ed25519, derived from a seed, so its fingerprint is reproducible
* cipher         chacha20-poly1305@openssh.com (authenticated: no separate MAC)
* user auth      "password" and, on request, "keyboard-interactive"
* channels       "direct-tcpip", really forwarded to a TCP port of this machine, and
                 "session" with "exec", answered by the Python function `run_command`

NOT FOR PRODUCTION: the cryptography is not constant-time and the credentials are fake.

In a test::

    with FakeSSHServer(user="tester", password="not-a-secret",
                       forward_map={6001: 16001}) as server:
        subprocess.Popen(["plink", "-ssh", "-batch", "-N",
                          "-P", str(server.port), "-hostkey", server.fingerprint,
                          "-pwfile", pwfile, "-L", "6001:localhost:6001",
                          "tester@127.0.0.1"])
        server.wait_for("auth-ok")
        server.freeze()             # stop answering, connections stay open
        server.unfreeze()
        server.drop_all("fin")      # or "rst", or "disconnect"

`forward_map` is needed because client and server share one machine: with
"-L 6001:localhost:6001" plink listens on 6001, so a server that connected to
localhost:6001 would reach plink itself. {6001: 16001} sends it to 16001 instead.

From the command line::

    python fake_ssh_server.py --port 2222 --user tester --password not-a-secret \
                              --map 6001=16001
"""

from __future__ import annotations

import argparse
import array
import base64
import functools
import hashlib
import hmac
import os
import queue
import socket
import struct
import sys
import threading
import time

BIND_ADDRESS = "127.0.0.1"  # deliberately not configurable
LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}

MSG_DISCONNECT, MSG_IGNORE, MSG_UNIMPLEMENTED, MSG_DEBUG = 1, 2, 3, 4
MSG_SERVICE_REQUEST, MSG_SERVICE_ACCEPT = 5, 6
MSG_KEXINIT, MSG_NEWKEYS, MSG_KEX_ECDH_INIT, MSG_KEX_ECDH_REPLY = 20, 21, 30, 31
MSG_USERAUTH_REQUEST, MSG_USERAUTH_FAILURE = 50, 51
MSG_USERAUTH_SUCCESS, MSG_USERAUTH_BANNER = 52, 53
MSG_USERAUTH_INFO_REQUEST, MSG_USERAUTH_INFO_RESPONSE = 60, 61
MSG_GLOBAL_REQUEST, MSG_REQUEST_SUCCESS, MSG_REQUEST_FAILURE = 80, 81, 82
MSG_CHANNEL_OPEN, MSG_CHANNEL_OPEN_CONFIRMATION, MSG_CHANNEL_OPEN_FAILURE = 90, 91, 92
MSG_CHANNEL_WINDOW_ADJUST, MSG_CHANNEL_DATA, MSG_CHANNEL_EXTENDED_DATA = 93, 94, 95
MSG_CHANNEL_EOF, MSG_CHANNEL_CLOSE, MSG_CHANNEL_REQUEST = 96, 97, 98
MSG_CHANNEL_SUCCESS, MSG_CHANNEL_FAILURE = 99, 100

KEX_ALGORITHMS = [b"curve25519-sha256", b"curve25519-sha256@libssh.org"]
HOST_KEY_ALGORITHM = b"ssh-ed25519"
CIPHER = b"chacha20-poly1305@openssh.com"
WINDOW_SIZE = 2 * 1024 * 1024
MAX_PACKET = 32768


# --------------------------------------------------------------------------- crypto

_P = 2**255 - 19


def x25519(scalar: bytes, point: bytes) -> bytes:
    """Curve25519 scalar multiplication (RFC 7748)."""
    k = int.from_bytes(scalar, "little") & ~7 & ~(1 << 255) | (1 << 254)
    x1 = int.from_bytes(point, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swapped = 1, 0, x1, 1, 0
    for i in range(254, -1, -1):
        bit = (k >> i) & 1
        if swapped != bit:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swapped = bit
        a, b, c, d = x2 + z2, x2 - z2, x3 + z3, x3 - z3
        aa, bb, da, cb = a * a % _P, b * b % _P, d * a % _P, c * b % _P
        e = aa - bb
        x3, z3 = (da + cb) ** 2 % _P, x1 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + 121665 * e) % _P
    if swapped:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


X25519_BASE = (9).to_bytes(32, "little")

_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_BY = 4 * pow(5, _P - 2, _P) % _P
_BX = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_B = (_BX, _BY, 1, _BX * _BY % _P)


def _ed_add(p, q):
    a, b = (p[1] - p[0]) * (q[1] - q[0]) % _P, (p[1] + p[0]) * (q[1] + q[0]) % _P
    c, d = 2 * p[3] * q[3] * _D % _P, 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _ed_base_mul(n: int) -> bytes:
    """n * B, encoded."""
    q, p = (0, 1, 1, 0), _B
    while n:
        if n & 1:
            q = _ed_add(q, p)
        p = _ed_add(p, p)
        n >>= 1
    inv = pow(q[2], _P - 2, _P)
    x, y = q[0] * inv % _P, q[1] * inv % _P
    return (y | (x & 1) << 255).to_bytes(32, "little")


class Ed25519Key:
    """An ssh-ed25519 host key derived from any text or bytes seed (RFC 8032)."""

    def __init__(self, seed: str | bytes):
        if isinstance(seed, str):
            seed = seed.encode()
        if len(seed) != 32:
            seed = hashlib.sha256(seed).digest()
        digest = hashlib.sha512(seed).digest()
        self._a = int.from_bytes(digest[:32], "little") & ~7 & ~(1 << 255) | (1 << 254)
        self._prefix = digest[32:]
        self.public = _ed_base_mul(self._a)
        self.blob = _string(HOST_KEY_ALGORITHM) + _string(self.public)

    def sign(self, message: bytes) -> bytes:
        def h(*parts):
            return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little") % _L

        r = h(self._prefix, message)
        big_r = _ed_base_mul(r)
        s = (r + h(big_r, self.public, message) * self._a) % _L
        return big_r + s.to_bytes(32, "little")

    @property
    def fingerprint(self) -> str:
        digest = base64.b64encode(hashlib.sha256(self.blob).digest())
        return "SHA256:" + digest.rstrip(b"=").decode()


@functools.lru_cache(maxsize=64)
def _lanes(n: int) -> tuple[int, int]:
    ones = int.from_bytes(b"\1\0\0\0\0\0\0\0" * n, "little")
    return ones, ones * 0xFFFFFFFF


def chacha20_stream(key: bytes, nonce: bytes, counter: int, blocks: int) -> bytes:
    """ChaCha20 key stream (64-bit counter, 64-bit nonce).

    All blocks are computed at once: each state word is one big integer holding one
    64-bit lane per block. That is what makes pure Python fast enough here.
    """
    ones, mask = _lanes(blocks)
    x = [w * ones for w in struct.unpack("<4I8I", b"expand 32-byte k" + key)]
    x.append(int.from_bytes(struct.pack(f"<{blocks}Q", *range(counter, counter + blocks)), "little"))
    x.append(0)
    x += [w * ones for w in struct.unpack("<2I", nonce)]
    start = tuple(x)
    for _ in range(10):
        for a, b, c, d in ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
                           (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14)):
            xa, xb, xc, xd = x[a], x[b], x[c], x[d]
            xa = (xa + xb) & mask
            xd ^= xa
            xd = (xd << 16 | xd >> 16) & mask
            xc = (xc + xd) & mask
            xb ^= xc
            xb = (xb << 12 | xb >> 20) & mask
            xa = (xa + xb) & mask
            xd ^= xa
            xd = (xd << 8 | xd >> 24) & mask
            xc = (xc + xd) & mask
            xb ^= xc
            xb = (xb << 7 | xb >> 25) & mask
            x[a], x[b], x[c], x[d] = xa, xb, xc, xd
    out = array.array("I", bytes(64 * blocks))
    for i in range(16):
        word = ((x[i] + start[i]) & mask).to_bytes(8 * blocks, "little")
        out[i::16] = array.array("I", word)[::2]
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _xor(data: bytes, stream: bytes) -> bytes:
    n = len(data)
    return (int.from_bytes(data, "little") ^ int.from_bytes(stream[:n], "little")).to_bytes(n, "little")


def poly1305(key: bytes, message: bytes) -> bytes:
    r = int.from_bytes(key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s, acc, p = int.from_bytes(key[16:], "little"), 0, 2**130 - 5
    for i in range(0, len(message), 16):
        acc = (acc + int.from_bytes(message[i:i + 16] + b"\1", "little")) * r % p
    return ((acc + s) & (2**128 - 1)).to_bytes(16, "little")


class _ChaChaPoly:
    """chacha20-poly1305@openssh.com, one direction."""

    def __init__(self, key: bytes):
        self._main, self._header = key[:32], key[32:]

    def _length(self, seq: int, field: bytes) -> bytes:
        return _xor(field, chacha20_stream(self._header, struct.pack(">Q", seq), 0, 1))

    def encrypt(self, seq: int, packet: bytes) -> bytes:
        body = packet[4:]
        stream = chacha20_stream(self._main, struct.pack(">Q", seq), 0, 1 + (len(body) + 63) // 64)
        sealed = self._length(seq, packet[:4]) + _xor(body, stream[64:])
        return sealed + poly1305(stream[:32], sealed)

    def packet_length(self, seq: int, field: bytes) -> int:
        return int.from_bytes(self._length(seq, field), "big")

    def decrypt(self, seq: int, field: bytes, body: bytes, tag: bytes) -> bytes:
        stream = chacha20_stream(self._main, struct.pack(">Q", seq), 0, 1 + (len(body) + 63) // 64)
        if not hmac.compare_digest(poly1305(stream[:32], field + body), tag):
            raise ProtocolError("bad message authentication code")
        return _xor(body, stream[64:])


# ------------------------------------------------------------------------ wire format

class ProtocolError(Exception):
    pass


def _u32(n: int) -> bytes:
    return struct.pack(">I", n)


def _string(data: bytes | str) -> bytes:
    if isinstance(data, str):
        data = data.encode()
    return _u32(len(data)) + data


def _mpint(n: int) -> bytes:
    return _string(n.to_bytes(n.bit_length() // 8 + 1, "big") if n else b"")


class _Reader:
    def __init__(self, data: bytes, pos: int = 0):
        self.data, self.pos = data, pos

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise ProtocolError("truncated packet")
        self.pos += n
        return self.data[self.pos - n:self.pos]

    def byte(self) -> int:
        return self.take(1)[0]

    def u32(self) -> int:
        return int.from_bytes(self.take(4), "big")

    def string(self) -> bytes:
        return self.take(self.u32())

    def text(self) -> str:
        return self.string().decode("utf-8", "replace")


# --------------------------------------------------------------------------- channels

class _Channel:
    """One direct-tcpip channel, tied to one TCP connection to the target."""

    def __init__(self, conn: _Connection, local_id: int, remote_id: int,
                 window: int, max_packet: int, sock: socket.socket):
        self.conn, self.id, self.remote_id, self.sock = conn, local_id, remote_id, sock
        self.window, self.max_packet = window, min(max_packet, MAX_PACKET)
        self.changed = threading.Condition()
        self.sending = threading.Lock()     # nothing may follow CHANNEL_CLOSE on the wire
        self.to_target: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self.eof_sent = self.eof_received = self.close_sent = self.dead = False
        self.inner: socket.socket | None = None     # "session" only: the command's end of `sock`

    def start(self) -> None:
        for target in (self._target_to_client, self._client_to_target):
            threading.Thread(target=target, daemon=True, name=f"channel-{self.id}").start()

    def add_window(self, n: int) -> None:
        with self.changed:
            self.window += n
            self.changed.notify_all()

    def _send(self, kind: int, body: bytes = b"") -> None:
        with self.sending:
            if not self.close_sent:
                self.close_sent = kind == MSG_CHANNEL_CLOSE
                self.conn.send(bytes([kind]) + _u32(self.remote_id) + body)

    def _target_to_client(self) -> None:
        try:
            while True:
                with self.changed:
                    self.changed.wait_for(lambda: self.window > 0 or self.dead)
                    if self.dead:
                        return
                    room = min(self.window, self.max_packet)
                data = self.sock.recv(room)
                if not data:
                    break
                with self.changed:
                    self.window -= len(data)
                self._send(MSG_CHANNEL_DATA, _string(data))
            self._send(MSG_CHANNEL_EOF)
            self.eof_sent = True
            if self.eof_received:
                self.send_close()
        except OSError:
            self.send_close()

    def _client_to_target(self) -> None:
        used = 0
        try:
            while (data := self.to_target.get()) is not None:
                self.sock.sendall(data)
                used += len(data)
                if used >= WINDOW_SIZE // 2:
                    self._send(MSG_CHANNEL_WINDOW_ADJUST, _u32(used))
                    used = 0
            if not self.dead:
                self.sock.shutdown(socket.SHUT_WR)
                if self.eof_sent:
                    self.send_close()
        except OSError:
            self.send_close()

    def run(self, run_command, command: str) -> None:
        """Answer an "exec" request: run_command(command, stdout, write_stderr) -> exit status."""
        def write_stderr(text: str) -> None:
            self._send(MSG_CHANNEL_EXTENDED_DATA, _u32(1) + _string(text))

        try:
            mode = "rwb" if getattr(run_command, "duplex", False) else "wb"
            # A subprocess needs a real file descriptor. BufferedRWPair has none.
            buffering = 0 if getattr(run_command, "unbuffered", False) else -1
            with self.inner.makefile(mode, buffering=buffering) as stdout:
                status = run_command(command, stdout, write_stderr)
            self._send(MSG_CHANNEL_REQUEST, _string("exit-status") + b"\0" + _u32(status))
        except OSError:
            pass                                    # the client went away
        self.inner.close()

    def send_close(self) -> None:
        try:
            self._send(MSG_CHANNEL_CLOSE)
        except OSError:
            pass

    def destroy(self) -> None:
        with self.changed:
            self.dead = True
            self.changed.notify_all()
        self.to_target.put(None)
        _close(self.sock)
        if self.inner:
            _close(self.inner)


def _close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


# ------------------------------------------------------------------------- connection

class _Connection:
    def __init__(self, server: FakeSSHServer, sock: socket.socket, number: int):
        self.server, self.sock, self.number = server, sock, number
        self.session_id = b""
        self.strict = False
        self.recv_seq = self.send_seq = 0
        self.recv_cipher: _ChaChaPoly | None = None
        self.send_cipher: _ChaChaPoly | None = None
        self._send_lock = threading.Lock()
        self._kex_idle = threading.Event()  # cleared while a key exchange is running
        self._buffer = bytearray()
        self.channels: dict[int, _Channel] = {}
        self._next_channel = 0
        self.authenticated = False
        self.auth_failures = 0
        self.closed = False
        self._pongs: queue.SimpleQueue[int] = queue.SimpleQueue()

    # -- packets

    def _read(self, n: int) -> bytes:
        while len(self._buffer) < n:
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError("client closed the connection")
            self._buffer += data
        out = bytes(self._buffer[:n])
        del self._buffer[:n]
        return out

    def send(self, payload: bytes) -> None:
        during_kex = payload[0] < 50 and payload[0] not in (MSG_SERVICE_REQUEST, MSG_SERVICE_ACCEPT)
        while True:
            if not during_kex:
                self._kex_idle.wait()
            self.server.answering.wait()
            with self._send_lock:
                if self.closed:
                    raise ConnectionError("connection closed")
                if during_kex or self._kex_idle.is_set():
                    self._send_now(payload)
                    return

    def _send_now(self, payload: bytes) -> None:
        # The length field counts for the padding only when it is not encrypted apart.
        prefix = 1 if self.send_cipher else 5
        padding = 8 - (prefix + len(payload)) % 8
        if padding < 4:
            padding += 8
        packet = _u32(1 + len(payload) + padding) + bytes([padding]) + payload + os.urandom(padding)
        if self.send_cipher:
            packet = self.send_cipher.encrypt(self.send_seq, packet)
        self.send_seq = (self.send_seq + 1) & 0xFFFFFFFF
        self.sock.sendall(packet)

    def recv(self) -> bytes:
        field = self._read(4)
        if self.recv_cipher:
            length = self.recv_cipher.packet_length(self.recv_seq, field)
        else:
            length = int.from_bytes(field, "big")
        if not 2 <= length <= 256 * 1024:
            raise ProtocolError(f"bad packet length {length}")
        body = self._read(length)
        if self.recv_cipher:
            body = self.recv_cipher.decrypt(self.recv_seq, field, body, self._read(16))
        self.recv_seq = (self.recv_seq + 1) & 0xFFFFFFFF
        self.server.answering.wait()
        return body[1:length - body[0]]

    def disconnect(self, reason: int, text: str) -> None:
        self.send(bytes([MSG_DISCONNECT]) + _u32(reason) + _string(text) + _string(b""))

    # -- life cycle

    def run(self) -> None:
        error = ""
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.server.answering.wait()
            self.sock.sendall(self.server.version + b"\r\n")
            line = b""
            while not line.endswith(b"\n"):
                line += self._read(1)
                if len(line) > 255:
                    raise ProtocolError("version line too long")
            self.client_version = line.rstrip(b"\r\n")
            if not self.client_version.startswith(b"SSH-2.0-"):
                raise ProtocolError(f"not an SSH-2 client: {self.client_version!r}")
            self.server.record("client-version", self.client_version.decode("latin-1"))
            self._key_exchange(None)
            while True:
                self._dispatch(self.recv())
        except (OSError, ProtocolError) as exc:
            error = str(exc)
        finally:
            self.close()
            self.server._finished(self, error)

    def close(self, reset: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        if reset:
            fmt = "hh" if sys.platform == "win32" else "ii"
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(fmt, 1, 0))
            if sys.platform != "win32":         # there a socket somebody is reading stays open
                self.sock.shutdown(socket.SHUT_RD)
            self.sock.close()
        else:
            _close(self.sock)
        self._kex_idle.set()
        for channel in list(self.channels.values()):
            channel.destroy()

    # -- key exchange

    def _key_exchange(self, client_kexinit: bytes | None) -> None:
        """Run one key exchange; client_kexinit is given when the client asked for it."""
        with self._send_lock:
            self._kex_idle.clear()
        kex_names = list(KEX_ALGORITHMS)
        if self.server.strict_kex and not self.session_id:
            kex_names.append(b"kex-strict-s-v00@openssh.com")
        lists = [kex_names, [HOST_KEY_ALGORITHM], [CIPHER], [CIPHER], [b"hmac-sha2-256"],
                 [b"hmac-sha2-256"], [b"none"], [b"none"], [], []]
        ours = (bytes([MSG_KEXINIT]) + os.urandom(16)
                + b"".join(_string(b",".join(names)) for names in lists) + b"\0" + _u32(0))
        self.send(ours)
        theirs = client_kexinit or self.recv()
        if theirs[0] != MSG_KEXINIT:
            raise ProtocolError(f"expected KEXINIT, got message {theirs[0]}")
        reader = _Reader(theirs, 17)
        offered = [reader.string().split(b",") for _ in range(10)]
        guess_follows = reader.byte()
        if not self.session_id:
            self.strict = self.server.strict_kex and b"kex-strict-c-v00@openssh.com" in offered[0]
        for wanted, names in ((KEX_ALGORITHMS, offered[0]), ([HOST_KEY_ALGORITHM], offered[1]),
                              ([CIPHER], offered[2]), ([CIPHER], offered[3])):
            if not set(wanted) & set(names):
                self.disconnect(3, f"no common algorithm for {wanted[0].decode()}")
                raise ProtocolError(f"client does not offer {wanted[0].decode()}")
        if guess_follows and offered[0][0] not in KEX_ALGORITHMS:
            self.recv()
        message = self._recv_kex()
        if message[0] != MSG_KEX_ECDH_INIT:
            raise ProtocolError(f"expected KEX_ECDH_INIT, got message {message[0]}")
        client_public = _Reader(message, 1).string()
        private = os.urandom(32)
        public = x25519(private, X25519_BASE)
        secret = _mpint(int.from_bytes(x25519(private, client_public), "big"))
        key = self.server.host_key
        exchange_hash = hashlib.sha256(
            _string(self.client_version) + _string(self.server.version) + _string(theirs)
            + _string(ours) + _string(key.blob) + _string(client_public) + _string(public)
            + secret).digest()
        first = not self.session_id
        self.session_id = self.session_id or exchange_hash
        signature = _string(HOST_KEY_ALGORITHM) + _string(key.sign(exchange_hash))
        self.send(bytes([MSG_KEX_ECDH_REPLY]) + _string(key.blob) + _string(public) + _string(signature))

        def derive(letter: bytes) -> bytes:
            k1 = hashlib.sha256(secret + exchange_hash + letter + self.session_id).digest()
            return k1 + hashlib.sha256(secret + exchange_hash + k1).digest()

        with self._send_lock:
            self._send_now(bytes([MSG_NEWKEYS]))
            self.send_cipher = _ChaChaPoly(derive(b"D"))
            if self.strict:
                self.send_seq = 0
        message = self._recv_kex()
        if message[0] != MSG_NEWKEYS:
            raise ProtocolError(f"expected NEWKEYS, got message {message[0]}")
        self.recv_cipher = _ChaChaPoly(derive(b"C"))
        if self.strict:
            self.recv_seq = 0
        self._kex_idle.set()
        self.server.record("kex-done" if first else "rekey-done")

    def _recv_kex(self) -> bytes:
        while True:
            message = self.recv()
            if message[0] == MSG_DISCONNECT:
                self._dispatch(message)
            if message[0] not in (MSG_IGNORE, MSG_DEBUG):
                return message

    # -- messages

    def _dispatch(self, message: bytes) -> None:
        kind, r = message[0], _Reader(message, 1)
        if kind in (MSG_IGNORE, MSG_DEBUG, MSG_UNIMPLEMENTED):
            self.server.record({MSG_IGNORE: "ignore", MSG_DEBUG: "debug"}.get(kind, "unimplemented"))
        elif kind == MSG_DISCONNECT:
            reason, text = r.u32(), r.text()
            self.server.record("client-disconnect", f"{reason}: {text}")
            raise ConnectionError("client sent disconnect")
        elif kind == MSG_KEXINIT:
            self._key_exchange(message)
        elif kind == MSG_SERVICE_REQUEST:
            name = r.string()
            if name != b"ssh-userauth":
                self.disconnect(7, "service not available")
                raise ProtocolError(f"service {name!r} requested")
            self.send(bytes([MSG_SERVICE_ACCEPT]) + _string(name))
            if self.server.banner:
                self.send(bytes([MSG_USERAUTH_BANNER]) + _string(self.server.banner) + _string(b""))
        elif kind == MSG_USERAUTH_REQUEST:
            self._userauth(r)
        elif kind == MSG_USERAUTH_INFO_RESPONSE:
            answers = [r.text() for _ in range(r.u32())]
            self._password_result("keyboard-interactive", self._auth_user, answers[0] if answers else "")
        elif not self.authenticated:
            self.disconnect(2, "not authenticated")
            raise ProtocolError(f"message {kind} before authentication")
        elif kind == MSG_GLOBAL_REQUEST:
            name, want_reply = r.text(), r.byte()
            self.server.record("global-request", name)
            if want_reply:  # RFC 4254: an unknown request (a keepalive too) gets FAILURE
                self.send(bytes([MSG_REQUEST_FAILURE]))
        elif kind in (MSG_REQUEST_SUCCESS, MSG_REQUEST_FAILURE):
            self._pongs.put(kind)
        elif kind == MSG_CHANNEL_OPEN:
            self._channel_open(r)
        elif MSG_CHANNEL_WINDOW_ADJUST <= kind <= MSG_CHANNEL_REQUEST:
            self._channel_message(kind, r)
        else:
            self.send(bytes([MSG_UNIMPLEMENTED]) + _u32(self.recv_seq - 1 & 0xFFFFFFFF))

    # -- user authentication

    def _userauth(self, r: _Reader) -> None:
        user, _service, method = r.text(), r.string(), r.text()
        if self.authenticated:
            return
        self._auth_user = user
        if method == "password" and method in self.server.auth_methods:
            r.byte()
            self._password_result(method, user, r.text())
        elif method == "keyboard-interactive" and method in self.server.auth_methods:
            self.send(bytes([MSG_USERAUTH_INFO_REQUEST]) + _string(b"") * 3 + _u32(1)
                      + _string("Password: ") + b"\0")
        else:
            self.server.record("auth-method", f"{method} for {user}")
            self._auth_failure()

    def _password_result(self, method: str, user: str, password: str) -> None:
        server = self.server
        if server.auth_delay:
            time.sleep(server.auth_delay)
        expected = server.password if user == server.user else server.other_users.get(user, "")
        good = (not server.reject_password and bool(expected)
                and hmac.compare_digest(password.encode(), expected.encode()))
        if good:
            self.authenticated = True
            server.record("auth-ok", f"{method} for {user}")
            self.send(bytes([MSG_USERAUTH_SUCCESS]))
            return
        server.record("auth-failed", f"{method} for {user}")
        self.auth_failures += 1
        if self.auth_failures >= server.max_auth_tries:
            self.disconnect(2, "Too many authentication failures")
            raise ConnectionError("too many authentication failures")
        self._auth_failure()

    def _auth_failure(self) -> None:
        methods = ",".join(self.server.auth_methods)
        self.send(bytes([MSG_USERAUTH_FAILURE]) + _string(methods) + b"\0")

    # -- channels

    def _channel_open(self, r: _Reader) -> None:
        kind, remote_id, window, max_packet = r.text(), r.u32(), r.u32(), r.u32()

        def refuse(reason: int, text: str) -> None:
            self.server.record("channel-refused", text)
            self.send(bytes([MSG_CHANNEL_OPEN_FAILURE]) + _u32(remote_id) + _u32(reason)
                      + _string(text) + _string(b""))

        def accept(sock: socket.socket) -> _Channel:
            channel = _Channel(self, self._next_channel, remote_id, window, max_packet, sock)
            self.channels[channel.id] = channel
            self._next_channel += 1
            self.send(bytes([MSG_CHANNEL_OPEN_CONFIRMATION]) + _u32(remote_id) + _u32(channel.id)
                      + _u32(WINDOW_SIZE) + _u32(MAX_PACKET))
            return channel

        if kind == "session" and self.server.run_command:
            sock, inner = socket.socketpair()
            accept(sock).inner = inner              # it starts with the "exec" request
            return None
        if kind != "direct-tcpip":
            return refuse(3, f"unknown channel type {kind}")
        host, port = r.text(), r.u32()
        self.server.record("channel-open", f"{host}:{port}")
        if self.server.refuse_forwarding:
            return refuse(1, "open failed")
        if host.lower() not in LOCAL_NAMES:
            return refuse(1, "only this machine can be reached")
        try:
            # On loopback this answers at once, so it may run in the reading thread.
            sock = socket.create_connection(
                (BIND_ADDRESS, self.server.forward_map.get(port, port)), timeout=5)
        except OSError:
            return refuse(2, "Connection refused")
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        accept(sock).start()

    def _channel_message(self, kind: int, r: _Reader) -> None:
        channel = self.channels.get(r.u32())
        if channel is None:
            return
        if kind == MSG_CHANNEL_DATA:
            channel.to_target.put(r.string())
        elif kind == MSG_CHANNEL_WINDOW_ADJUST:
            channel.add_window(r.u32())
        elif kind == MSG_CHANNEL_EOF:
            channel.eof_received = True
            channel.to_target.put(None)
        elif kind == MSG_CHANNEL_CLOSE:
            channel.send_close()
            channel.destroy()
            del self.channels[channel.id]
            self.server.record("channel-closed", str(channel.id))
        elif kind == MSG_CHANNEL_REQUEST:
            name, wants_reply = r.text(), r.byte()
            known = name == "exec" and channel.inner is not None
            if wants_reply:
                self.send(bytes([MSG_CHANNEL_SUCCESS if known else MSG_CHANNEL_FAILURE])
                          + _u32(channel.remote_id))
            if known:
                command = r.text()
                self.server.record("exec", command)
                channel.start()
                threading.Thread(target=channel.run, args=(self.server.run_command, command),
                                 daemon=True, name=f"exec-{channel.id}").start()

    def ping(self, timeout: float) -> bool:
        """Send an OpenSSH-style keepalive; True when the client answers in time."""
        self.send(bytes([MSG_GLOBAL_REQUEST]) + _string("keepalive@openssh.com") + b"\1")
        try:
            self._pongs.get(timeout=timeout)
            return True
        except queue.Empty:
            return False


# ----------------------------------------------------------------------------- server

class FakeSSHServer:
    """The server. All options are plain attributes and may be changed while it runs."""

    def __init__(self, port: int = 0, user: str = "tester", password: str = "not-a-secret",
                 host_key_seed: str | bytes = "fake-ssh-server", *,
                 forward_map: dict[int, int] | None = None,
                 auth_methods: tuple[str, ...] = ("password",),
                 reject_password: bool = False, refuse_forwarding: bool = False,
                 max_auth_tries: int = 6, auth_delay: float = 0.0, banner: str = "",
                 strict_kex: bool = True, version: str = "SSH-2.0-FakeSSH_1.0", log=None):
        self.port, self.user, self.password = port, user, password
        self.host_key = Ed25519Key(host_key_seed)
        self.forward_map = dict(forward_map or {})
        self.auth_methods = auth_methods
        self.reject_password, self.refuse_forwarding = reject_password, refuse_forwarding
        self.max_auth_tries, self.auth_delay = max_auth_tries, auth_delay
        self.banner, self.strict_kex, self.version = banner, strict_kex, version.encode()
        self.log = log
        self.run_command = None         # function that answers "exec": see _Channel.run
        self.other_users: dict[str, str] = {}   # user name -> password, besides `user`
        self.answering = threading.Event()
        self.answering.set()
        self.events: list[tuple[float, str, str]] = []  # (time.monotonic(), name, detail)
        self._changed = threading.Condition()
        self.connections: list[_Connection] = []
        self._listener: socket.socket | None = None
        self._count = 0

    @property
    def fingerprint(self) -> str:
        """The host key fingerprint as plink's -hostkey wants it: 'SHA256:...'."""
        return self.host_key.fingerprint

    # -- start and stop

    def start(self) -> FakeSSHServer:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((BIND_ADDRESS, self.port))
        listener.listen(16)
        self.port = listener.getsockname()[1]
        self._listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True, name="ssh-accept").start()
        return self

    def stop(self) -> None:
        if self._listener:
            _close(self._listener)
            self._listener = None
        self.answering.set()
        self.drop_all()

    def __enter__(self) -> FakeSSHServer:
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                sock, address = listener.accept()
            except OSError:
                return
            self._count += 1
            connection = _Connection(self, sock, self._count)
            with self._changed:
                self.connections.append(connection)
            self.record("connected", f"port {address[1]}")
            threading.Thread(target=connection.run, daemon=True, name=f"ssh-{self._count}").start()

    def _finished(self, connection: _Connection, error: str) -> None:
        with self._changed:
            if connection in self.connections:
                self.connections.remove(connection)
        self.record("disconnected", error)

    # -- faults on command

    def drop_all(self, how: str = "fin") -> None:
        """Cut every connection: "fin" (closed), "rst" (reset) or "disconnect" (SSH message)."""
        with self._changed:
            connections = list(self.connections)
        for connection in connections:
            if how == "disconnect":
                try:
                    connection.disconnect(11, "server is shutting down")
                except OSError:
                    pass
            connection.close(reset=how == "rst")

    def freeze(self) -> None:
        """Stop answering. TCP connections stay open and new ones are accepted in silence."""
        self.answering.clear()

    def unfreeze(self) -> None:
        self.answering.set()

    def ping_clients(self, timeout: float = 5.0) -> list[bool]:
        """Send a keepalive to every logged-in client and report who answered."""
        with self._changed:
            connections = [c for c in self.connections if c.authenticated]
        return [connection.ping(timeout) for connection in connections]

    # -- events

    def record(self, name: str, detail: str = "") -> None:
        with self._changed:
            self.events.append((time.monotonic(), name, detail))
            self._changed.notify_all()
        if self.log:
            self.log(f"{name} {detail}".rstrip())

    def count(self, name: str) -> int:
        with self._changed:
            return sum(1 for event in self.events if event[1] == name)

    def wait_for(self, name: str, timeout: float = 10.0, times: int = 1) -> bool:
        """Wait until an event was recorded that many times since the server was created."""
        with self._changed:
            return self._changed.wait_for(
                lambda: sum(1 for event in self.events if event[1] == name) >= times, timeout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake SSH-2 server for tests, on 127.0.0.1 only.")
    parser.add_argument("--port", type=int, default=2222)
    parser.add_argument("--user", default="tester")
    parser.add_argument("--password", default="not-a-secret", help="a made-up one")
    parser.add_argument("--seed", default="fake-ssh-server", help="host key seed")
    parser.add_argument("--map", action="append", default=[], metavar="PORT=REALPORT",
                        help="forward requests for PORT to REALPORT (may be repeated)")
    parser.add_argument("--keyboard-interactive", action="store_true",
                        help="offer keyboard-interactive instead of password")
    parser.add_argument("--reject-password", action="store_true")
    parser.add_argument("--refuse-forwarding", action="store_true")
    parser.add_argument("--banner", default="")
    args = parser.parse_args(argv)
    server = FakeSSHServer(
        args.port, args.user, args.password, args.seed,
        forward_map={int(a): int(b) for a, b in (item.split("=") for item in args.map)},
        auth_methods=("keyboard-interactive",) if args.keyboard_interactive else ("password",),
        reject_password=args.reject_password, refuse_forwarding=args.refuse_forwarding,
        banner=args.banner, log=lambda text: print(time.strftime("%H:%M:%S"), text, flush=True))
    server.start()
    print(f"listening on {BIND_ADDRESS}:{server.port}, user {args.user}, host key {server.fingerprint}")
    print("commands: fin, rst, disconnect, freeze, unfreeze, ping, quit", flush=True)
    try:
        while True:
            line = sys.stdin.readline()
            command = line.strip()
            if not line:  # no console attached: run until killed
                threading.Event().wait()
            elif command in ("fin", "rst", "disconnect"):
                server.drop_all(command)
            elif command in ("freeze", "unfreeze"):
                getattr(server, command)()
            elif command == "ping":
                print("answered:", server.ping_clients(), flush=True)
            elif command == "quit":
                break
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
