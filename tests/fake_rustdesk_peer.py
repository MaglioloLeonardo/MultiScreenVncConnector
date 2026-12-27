"""A pretend RustDesk computer for tests, reached by IP address and port.

It speaks the part of the protocol that "TCP tunneling" needs: it asks for the password, checks
the answer, then forwards the bytes to the destination the client asked for. It shows and
controls no screen. It listens on 127.0.0.1 only.
"""
from __future__ import annotations

import hashlib
import secrets
import socket
import threading


# ── bare-bones protobuf: numbers (type 0) and blocks of bytes (type 2) ──
def varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def field(number: int, value) -> bytes:
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    data = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(data)) + data


def parse(data: bytes) -> dict[int, object]:
    """The fields of a message; of a repeated field, the last one."""
    fields, i = {}, 0

    def number() -> int:
        nonlocal i
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value
            shift += 7

    while i < len(data):
        tag = number()
        kind = tag & 7
        if kind == 0:
            fields[tag >> 3] = number()
        elif kind in (1, 5):
            i += 8 if kind == 1 else 4
        elif kind == 2:
            size = number()
            fields[tag >> 3] = data[i:i + size]
            i += size
        else:
            raise ValueError(f"unexpected protobuf type {kind}")
    return fields


# ── packets: the length takes 1-4 bytes, its two low bits say how many ──
def pack(payload: bytes) -> bytes:
    n = len(payload)
    size = 1 if n <= 0x3F else 2 if n <= 0x3FFF else 3 if n <= 0x3FFFFF else 4
    return (n << 2 | size - 1).to_bytes(size, "little") + payload


def read_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


def unpack(sock: socket.socket) -> bytes:
    head = read_exact(sock, 1)
    head += read_exact(sock, head[0] & 3)
    return read_exact(sock, int.from_bytes(head, "little") >> 2)


SIGNED_ID, PUBLIC_KEY, TEST_DELAY, LOGIN_REQUEST, LOGIN_RESPONSE, HASH = 3, 4, 5, 7, 8, 9


class FakeRustDeskPeer:
    """`targets` limits the destinations: {(host, port) asked for: real (host, port)}."""

    def __init__(self, password: str = "test-rd", port: int = 0, targets: dict | None = None,
                 refuse: str = ""):
        self.password = password
        self.salt = secrets.token_hex(3)     # fixed, as with a permanent password
        self.targets = targets
        self.refuse = refuse                 # error to give even with the right password
        self.events: list[tuple[str, object]] = []
        self.sockets: set[socket.socket] = set()
        self.lock = threading.Lock()
        self.server = socket.create_server(("127.0.0.1", port))
        self.port = self.server.getsockname()[1]
        self.closing = False

    def start(self) -> "FakeRustDeskPeer":
        threading.Thread(target=self._accept, daemon=True).start()
        return self

    def stop(self) -> None:
        self.closing = True
        self.server.close()
        self.drop_all()

    def drop_all(self) -> None:
        """Like a line that drops: close the connections, but keep accepting new ones."""
        with self.lock:
            sockets, self.sockets = self.sockets, set()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def count(self, name: str) -> int:
        return sum(1 for event, _ in list(self.events) if event == name)

    def _accept(self) -> None:
        while True:
            try:
                sock, _ = self.server.accept()
            except OSError:
                return
            with self.lock:
                self.sockets.add(sock)
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        self.events.append(("connect", None))
        try:
            target = self._login(sock)
            if target:
                self._forward(sock, target)
        except (OSError, EOFError):
            self.events.append(("closed", None))
        finally:
            sock.close()

    def _login(self, sock: socket.socket) -> tuple[str, int] | None:
        salt, challenge = self.salt, secrets.token_hex(3)
        sock.sendall(pack(field(HASH, field(1, salt) + field(2, challenge))))
        first = hashlib.sha256((self.password + salt).encode()).digest()
        expected = hashlib.sha256(first + challenge.encode()).digest()
        while True:
            message = parse(unpack(sock))
            if LOGIN_REQUEST not in message:
                continue
            login = parse(message[LOGIN_REQUEST])
            forward = parse(login.get(8, b""))
            target = (forward.get(1, b"").decode(), forward.get(2, 0))
            self.events.append(("login", {"target": target, "version": login.get(11, b"").decode(),
                                          "mux": bool(forward.get(3)), "forward": 8 in login}))
            error = self.refuse
            if not login.get(2):
                error = "Empty Password"
            elif login[2] != expected:
                error = "Wrong Password"
            if error:
                self.events.append(("refused", error))
                sock.sendall(pack(field(LOGIN_RESPONSE, field(1, error))))
                continue
            real = target if self.targets is None else self.targets.get(target)
            if not real:
                text = f"Failed to access remote {target[0]}:{target[1]}, please make sure if it is open"
                self.events.append(("unreachable", target))
                sock.sendall(pack(field(LOGIN_RESPONSE, field(1, text))))
                return None
            info = field(1, "test") + field(2, "fake-pc") + field(3, "Linux") + field(7, "1.4.0")
            sock.sendall(pack(field(LOGIN_RESPONSE, field(2, info))))
            self.events.append(("login-ok", target))
            return real

    def _forward(self, sock: socket.socket, target: tuple[str, int]) -> None:
        with socket.create_connection(target, 5) as out:
            out.settimeout(None)            # the 5 seconds are only for connecting
            def copy(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while chunk := src.recv(65536):
                        dst.sendall(chunk)
                except OSError:
                    pass
                for s in (src, dst):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            back = threading.Thread(target=copy, args=(out, sock), daemon=True)
            back.start()
            copy(sock, out)
            back.join(5)
        self.events.append(("forward-end", target))
