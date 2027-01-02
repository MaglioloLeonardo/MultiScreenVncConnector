"""Low-latency H.265 over authenticated UDP, bootstrapped by a pinned SSH connection."""
from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import tailnet
from udp_sender import Cipher, MAX_REQUESTS, MTU, PORTS, PROBE, REQUEST, WINDOW


SERVER = Path(__file__).with_name("udp_sender.py")
MARKERS = {
    "VTM:noscreen": "The server could not find this X11 display",
    "VTM:denied": "X11 denied access to the display",
    "VTM:noffmpeg": "Install FFmpeg on the server for UDP video",
    "VTM:nohevc": "No working H.265 encoder on the server",
    "VTM:nocrypto": "Install python3-cryptography on the server for UDP video",
    "VTM:noport": "No free UDP port on the server in 49020-49059",
    "VTM:nopython": "Install Python 3 on the server for UDP video",
}


class _PathUnavailable(OSError):
    """No authenticated UDP reply from this address. Another address may work."""


def _destinations(host):
    """Try both IP families without trusting a DNS record as proof of reachability."""
    records = socket.getaddrinfo(host, 0, type=socket.SOCK_DGRAM)
    by_family = {}
    for family, _, _, _, address in records:
        if family in (socket.AF_INET, socket.AF_INET6):
            by_family.setdefault(family, {})[address] = None
    if not by_family:
        raise OSError("The video address has no IPv4 or IPv6 record")
    # Keep one broken address family from consuming the entire startup budget.
    queues = [list(addresses)[:2] for addresses in by_family.values()]
    for i in range(2):
        for family, addresses in zip(by_family, queues):
            if i < len(addresses):
                yield family, addresses[i]


def _launch(ipv6, capture, bind=""):
    # Keep the Windows command line short. The helper and capture command travel
    # on SSH stdin followed by 64 random bytes. The keys never enter Python source.
    if bind and (ipv6 or not tailnet.is_ip(bind)):
        raise OSError("Invalid Tailscale sender address")
    code = SERVER.read_bytes() + f"\nrun({ipv6!r}, {capture!r}, {bind!r})\n".encode()
    command = ("command -v python3 >/dev/null || { echo VTM:nopython; exit 3; }; "
               "exec python3 -I -u -c 'import sys, signal; signal.alarm(12); "
               f"exec(sys.stdin.buffer.read({len(code)}))' VTM-UDP")
    return command, code


class _Reorder:
    """Wait briefly for reordered packets, ask for missing ones, then skip the gap."""

    def __init__(self):
        self.pending = {}
        self.expected = 1
        self.retry = 0.0

    def push(self, seq, data, now):
        if seq >= self.expected:
            self.pending.setdefault(seq, (now, data))

    def drain(self, now, request):
        while self.pending:
            if self.expected in self.pending:
                _, data = self.pending.pop(self.expected)
                self.expected += 1
                yield data
                continue
            # Measure from receipt of the oldest waiting packet. Several gaps
            # in one burst share the same deadline instead of adding latency.
            since, _ = next(iter(self.pending.values()))
            last = max(self.pending)
            if last - self.expected >= WINDOW or now - since >= 0.075:
                self.expected = min(self.pending)
                yield None   # the partial access unit and its dependents are unusable
            elif now >= self.retry and now - since >= 0.005:
                missing = [n for n in range(self.expected, last) if n not in self.pending]
                request(missing[:MAX_REQUESTS])
                self.retry = now + 0.030
                break
            else:
                break


def _units(chunks):
    """Split Annex B at FFmpeg's access unit delimiters, including split start codes."""
    aud = b"\x00\x00\x01\x46"
    vps = b"\x00\x00\x01\x40"
    data = bytearray()
    synced = False
    for chunk in chunks:
        if chunk is None:
            data.clear()
            synced = False
            yield None
            continue
        start = max(0, len(data) - len(aud) + 1)
        data.extend(chunk)
        while (cut := data.find(aud, start)) >= 0:
            if cut and data.startswith(aud):
                if synced or data.find(vps, 0, cut) >= 0:
                    synced = True
                    yield bytes(data[:cut])
            del data[:cut]
            start = len(aud)
        if len(data) > 4 * 1024 * 1024:
            raise OSError("Invalid H.265 stream, check FFmpeg's hevc_metadata filter")


class _Stream:
    def __init__(self, options, remote_port, host, width, height, start_remote):
        self.user = options.user
        self.encoder = ""
        self.bytes = 0
        self._changed = threading.Condition()
        self._first = self._latest = self._error = self._remote = None
        self._started = self._closed = self._reachable = False
        self._thread = threading.Thread(target=self._run, daemon=True, name="VTM UDP video",
                                        args=(options, remote_port, host, width, height, start_remote))

    def read_frame(self, timeout=5):
        with self._changed:
            if not self._changed.wait_for(
                    lambda: self._closed or self._first is not None or self._latest is not None or self._error,
                    timeout):
                raise TimeoutError("No complete H.265 frame received over UDP")
            if self._closed:
                raise OSError("UDP stream closed")
            if self._first is not None:
                frame, self._first = self._first, None
            elif self._latest is not None:
                frame, self._latest = self._latest, None
            else:
                raise OSError(self._error)
            return frame

    def _disconnect(self):
        with self._changed:
            remote, self._remote = self._remote, None
        if remote:
            remote.close()

    def close(self):
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._disconnect()  # interrupts a stalled write or readline on the SSH pipes
        self._thread.join(timeout=0.3)

    def _run(self, options, remote_port, host, width, height, start_remote):
        try:
            import av
            from video_window import video_script

            if not all(type(v) is int for v in (options.disp, remote_port, width, height,
                                                 options.quality, options.mbit)):
                raise OSError("Invalid UDP capture parameters")
            capture = video_script(options, remote_port, width, height, udp=True)
            for family, address in _destinations(host):
                command, source = _launch(family == socket.AF_INET6, capture, (options.service_ip or host) if options.tailscale else "")
                for attempt in range(2):
                    if self._closed:
                        return
                    self._owner = self._reason = ""
                    self.encoder = ""
                    try:
                        self._session(start_remote, command, source, family, address, av, width, height)
                    except _PathUnavailable:
                        break
                    except OSError as exc:
                        if not attempt and not self._started and self._owner and self._owner != self.user \
                                and self._owner in options.users:
                            self.user = self._owner
                            continue
                        raise OSError(self._reason or str(exc)) from exc
                    return
            raise OSError("No authenticated UDP reply. Check the video address and UDP ports 49020-49059.")
        except ImportError:
            self._error = "UDP video requires PyAV and cryptography on this computer"
        except OSError as exc:
            self._error = str(exc) or "The UDP video connection failed"
        except Exception:
            self._error = "Could not start or decode the UDP video stream"
        finally:
            with self._changed:
                self._error = self._error or "The UDP video stream ended"
                self._changed.notify_all()

    def _messages(self, remote, ended):
        try:
            for message in remote.messages():
                marker, _, detail = message.partition(" ")
                if marker in ("VTM:cpu", "VTM:nvenc", "VTM:vaapi"):
                    self.encoder = marker[4:]
                if marker in MARKERS:
                    self._reason = MARKERS[marker]
                if marker == "VTM:denied":
                    self._owner = detail.strip()
        finally:
            ended.set()

    def _session(self, start_remote, command, source, family, address, av, width, height):
        keys = os.urandom(64)
        control, media = Cipher(keys[:32]), Cipher(keys[32:])
        ended = threading.Event()
        remote = start_remote(command, self.user)
        with self._changed:
            self._remote = remote
        messages = threading.Thread(target=self._messages, args=(remote, ended), daemon=True)
        messages.start()
        try:
            if self._closed:
                return
            remote.stdin.write(source + keys)
            remote.stdin.flush()
            line = remote.stdout.readline(128).strip().decode("ascii", "replace")
            marker, _, number = line.partition(" ")
            if marker == "VTM:noipv6":
                raise _PathUnavailable()
            if marker != "VTM:UDP" or not number.isdigit() or int(number) not in PORTS:
                raise OSError(MARKERS.get(marker, "SSH could not start the UDP sender"))
            try:
                sock = socket.socket(family, socket.SOCK_DGRAM)
            except OSError as exc:
                raise _PathUnavailable() from exc
            with sock:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                    sock.connect((address[0], int(number), *address[2:]))
                except OSError as exc:
                    raise _PathUnavailable() from exc
                decoder = None
                for unit in _units(self._chunks(sock, ended, control, media)):
                    if unit is None:
                        decoder = None
                        continue
                    if decoder is None:
                        decoder = av.CodecContext.create("hevc", "r")
                        decoder.thread_type = "SLICE"
                    for frame in decoder.decode(av.Packet(unit)):
                        if (frame.width, frame.height) != (width, height):
                            raise OSError("Unexpected dimensions in the UDP video stream")
                        with self._changed:
                            if not self._started:
                                self._first, self._started = frame, True
                            else:
                                self._latest = frame
                            self._changed.notify_all()
                raise OSError("The SSH session for UDP video ended")
        finally:
            self._disconnect()
            messages.join(timeout=0.2)

    def _chunks(self, sock, ended, control, media):
        token = PROBE
        incoming = _Reorder()
        heartbeat = 0
        probe_until = time.monotonic() + 1.5

        def send(missing=()):
            sock.send(control.seal(token + b"".join(REQUEST.pack(n) for n in missing)))

        while not self._closed and not ended.is_set():
            if token == PROBE and time.monotonic() >= probe_until:
                raise _PathUnavailable()
            try:
                if time.monotonic() >= heartbeat:
                    send()
                    heartbeat = time.monotonic() + (1 if self._started else 0.15)
                sock.settimeout(0.005 if incoming.pending else 0.05)
                packet = sock.recv(MTU + 1)
            except socket.timeout:
                pass
            except OSError as exc:
                if token == PROBE:
                    raise _PathUnavailable() from exc
                raise
            else:
                seq, data = media.open(packet)
                if seq < 0:
                    continue
                self.bytes += len(packet)
                if seq == 0 and token == PROBE and len(data) == len(PROBE):
                    token = data
                    self._reachable = True
                    send()
                elif seq > 0 and token != PROBE:
                    incoming.push(seq, data, time.monotonic())
            yield from incoming.drain(time.monotonic(), send)


def open_stream(options, remote_port, host, width, height, start_remote, timeout=12):
    """Return a live stream with its first decoded frame retained, or raise OSError."""
    stream = _Stream(options, remote_port, host, width, height, start_remote)
    stream._thread.start()
    try:
        with stream._changed:
            if not stream._changed.wait_for(lambda: stream._started or stream._error, timeout):
                if stream._reachable:
                    raise TimeoutError("UDP replied but no H.265 frame arrived. Check X11 access and FFmpeg.")
                raise TimeoutError("The SSH sender or UDP path did not respond in time.")
            if not stream._started:
                raise OSError(stream._error)
        return stream
    except BaseException:
        stream.close()
        raise
