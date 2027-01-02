"""Read the installed Tailscale client's device list. VTM never stores a VPN credential."""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import webbrowser
from dataclasses import dataclass

if sys.platform == "win32":
    import system_windows as system
else:
    import system_linux as system

NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
DOWNLOAD = "https://tailscale.com/download"
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,252}")
LOGIN = re.compile(rb"https://login\.tailscale\.com/a/[A-Za-z0-9_-]+(?=\s|$)")


def is_ip(value):
    try:
        return isinstance(value, str) and ipaddress.IPv4Address(value) in NETWORK
    except ValueError:
        return False


def valid(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        return False
    return is_ip(value) if re.fullmatch(r"[.0-9]+", value) else True


@dataclass(frozen=True)
class Device:
    ip: str
    dns: str
    host: str

    def matches(self, hint):
        name = hint.lower().rstrip(".")
        return bool(name) and name in (self.ip, self.dns, self.dns.split(".")[0], self.host)


@dataclass(frozen=True)
class Status:
    state: str
    devices: tuple[Device, ...] = ()

    def resolve(self, *hints):
        """Never guess from partial names, the first peer or the size of the network."""
        if self.state == "Running":
            for hint in hints:
                matches = {d.ip for d in self.devices if d.matches(hint)}
                if len(matches) == 1:
                    return matches.pop()
        return ""


def parse(data):
    if not isinstance(data, dict):
        return Status("Unavailable")
    state = data.get("BackendState")
    if state != "Running":
        return Status(state if state in ("Stopped", "Starting", "NeedsLogin", "NeedsMachineAuth")
                      else "Unavailable")
    devices = []
    peers = data.get("Peer") or {}
    if not isinstance(peers, dict):
        return Status("Unavailable")
    for item in (data.get("Self"), *peers.values()):
        if not isinstance(item, dict) or item.get("Expired"):
            continue
        addresses = item.get("TailscaleIPs")
        if not isinstance(addresses, list):
            continue
        ip = next((v for v in addresses if is_ip(v)), "")
        if ip:
            dns, host = (str(item.get(k) or "").lower().rstrip(".") for k in ("DNSName", "HostName"))
            devices.append(Device(ip, dns if valid(dns) else "", host if valid(host) else ""))
    return Status("Running", tuple(sorted(devices, key=lambda d: (d.dns or d.host, d.ip))))


def executable():
    # Avoid searching the application's writable directory for a sign-in helper.
    if sys.platform == "win32":
        paths = [Path(os.environ[k]) / "Tailscale" / "tailscale.exe"
                 for k in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)") if os.environ.get(k)]
    else:
        paths = [Path(p) for p in ("/usr/bin/tailscale", "/usr/local/bin/tailscale", "/snap/bin/tailscale")]
    return next((str(path) for path in paths if path.is_absolute() and path.is_file()), "")


def status():
    exe = executable()
    if not exe:
        return Status("Missing")
    try:
        reply = subprocess.run([exe, "status", "--json"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, **system.POPEN)
        return parse(json.loads(reply.stdout))
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return Status("Unavailable")


def connect():
    """Only invoked by the Connect button. Use the existing OS identity and preferences."""
    exe = executable()
    if not exe:
        webbrowser.open(DOWNLOAD)
        return
    try:
        with subprocess.Popen([exe, "up"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, **system.POPEN) as proc:
            limit = threading.Timer(100, proc.kill)
            limit.daemon = True
            limit.start()
            try:
                opened = False
                for line in proc.stdout:
                    match = LOGIN.search(line)
                    if match and not opened:
                        opened = webbrowser.open(match[0].decode("ascii"))
            finally:
                limit.cancel()
    except (OSError, subprocess.SubprocessError):
        return


def path_check(ip):
    """Report a point-in-time VPN path, independent of the application's UDP video."""
    exe = executable()
    if not exe or not is_ip(ip):
        return "Choose a device in your Tailscale network first."
    try:
        proc = subprocess.run([exe, "ping", "--c=4", "--timeout=2s", ip],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=10, **system.POPEN)
    except (OSError, subprocess.SubprocessError):
        return "Tailscale path check timed out or the client is unavailable."
    route = ""
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("pong from ") and " via " in line:
            via = line.rsplit(" via ", 1)[1]
            if via.startswith("DERP(") or "relay" in via.lower():
                route = "Relayed by Tailscale. Video can still work, with higher latency."
            elif re.match(r"(?:[0-9.]+|\[[0-9a-fA-F:]+\]):[0-9]+\s", via):
                route = "Direct Tailscale connection over UDP."
    return route or "No confirmed path. Check the device, access rules and Tailscale sign-in."


def advertised(output):
    """Extract one canonical address from a completed, host-key-verified SSH snapshot."""
    ips = {ip for ip in re.findall(r"^VTM:tailscale ([0-9.]+)$", output, re.MULTILINE) if is_ip(ip)}
    return ips.pop() if len(ips) == 1 else ""
