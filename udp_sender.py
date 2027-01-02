"""VNC Tunnel Manager's UDP sender. Sent to Linux over SSH, also imported by the viewer."""
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time


PORTS = range(49020, 49060)
MTU = 1200
PAYLOAD = MTU - 12 - 16     # AES-GCM nonce and tag
PROBE = bytes(32)
WINDOW = 512
REQUEST = struct.Struct("!I")
MAX_REQUESTS = 16


class Cipher:
    """One fresh key per direction per launch. Sequence zero is the path challenge."""

    def __init__(self, key):
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self.aead = AESGCM(key)
        self.invalid = InvalidTag
        self.sequence = 0

    def seal(self, data):
        if self.sequence >= 2 ** 31:
            raise OSError("Reconnect to renew the UDP session key")
        nonce = self.sequence.to_bytes(12, "big")
        self.sequence += 1
        return nonce + self.aead.encrypt(nonce, data, b"VTM-UDP-1")

    def open(self, packet):
        if 28 <= len(packet) <= MTU:
            try:
                plain = self.aead.decrypt(packet[:12], packet[12:], b"VTM-UDP-1")
                return int.from_bytes(packet[:12], "big"), plain
            except self.invalid:
                pass
        return -1, b""


def _serve(sock, control, media, command):
    """No capture until a peer has returned a challenge sent to its UDP source address."""
    token = os.urandom(len(PROBE))
    challenge = media.seal(token)
    peer = process = None
    last = -1
    cache = {}
    deadline = time.monotonic() + 10
    readers = [0, sock]    # stdin remains open for the life of the pinned SSH session
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select(readers, [], [], 0.25)
            if 0 in ready:  # EOF or unexpected input
                return
            if sock in ready:
                packet, addr = sock.recvfrom(MTU + 1)
                seq, data = control.open(packet)
                if seq > last and (peer is None or addr == peer):
                    if process is None and data == PROBE:
                        last, peer = seq, addr
                        sock.sendto(challenge, peer)
                    elif addr == peer and data.startswith(token):
                        last = seq
                        deadline = time.monotonic() + 6
                        if process is None:
                            sock.connect(peer)
                            process = subprocess.Popen(
                                ["/bin/sh", "-c", command], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
                            readers.append(process.stdout)
                        # Re-send only the original ciphertext. Ignore stale requests.
                        requests = data[len(token):]
                        if len(requests) <= MAX_REQUESTS * REQUEST.size and len(requests) % REQUEST.size == 0:
                            for (number,) in REQUEST.iter_unpack(requests):
                                if number in cache:
                                    sock.send(cache[number])
            if process and process.stdout in ready:
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    return
                for offset in range(0, len(chunk), PAYLOAD):
                    number = media.sequence
                    packet = media.seal(chunk[offset:offset + PAYLOAD])
                    cache[number] = packet
                    cache.pop(number - WINDOW, None)
                    sock.send(packet)
    finally:
        if process:
            # The shell can be probing an encoder, or already replaced by ffmpeg.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.stdout.close()
            process.wait()


def run(ipv6, command, bind=""):
    keys = sys.stdin.buffer.read(64)
    if len(keys) != 64:
        return
    signal.alarm(0)
    try:
        control, media = Cipher(keys[:32]), Cipher(keys[32:])
    except ImportError:
        print("VTM:nocrypto")
        return
    try:
        sock = socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        print("VTM:noipv6" if ipv6 else "VTM:noport")
        return
    with sock:
        if ipv6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        for port in PORTS:
            try:
                sock.bind((bind or ("::" if ipv6 else "0.0.0.0"), port))
                break
            except OSError:
                continue
        else:
            print("VTM:noport")
            return
        print("VTM:UDP", port)
        sock.settimeout(0.25)

        def disconnected(*_):
            raise SystemExit

        signal.signal(signal.SIGHUP, disconnected)
        signal.signal(signal.SIGTERM, disconnected)
        _serve(sock, control, media, command)
