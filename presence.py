"""One Linux server snapshot for every display, including viewers using other clients."""
from __future__ import annotations

import re


def script(ports: dict[int, int]) -> str:
    """Read the client ends of established loopback connections to the VNC servers.

    sshd makes the localhost connection under the login UID. This also works for
    compression (RFB still carries input), and ignores listening ports and ffmpeg.
    Include the server's VPN address for subsequent connections over Tailscale.
    """
    lookup = " ".join(f'p["{port:04X}"]={disp:d};' for disp, port in ports.items())
    return r"""
set -e
set -- /proc/net/tcp
if [ -e /proc/net/tcp6 ]; then set -- "$@" /proc/net/tcp6; fi
pairs=$(awk '
    BEGIN { LOOKUP }
    $4 == "01" {
        split($3, dest, ":")
        if (dest[1] ~ /^(0100007F|00000000000000000000000001000000|0000000000000000FFFF00000100007F)$/ &&
            dest[2] in p && $8 ~ /^[0-9]+$/ && !seen[dest[2],$8]++)
            print p[dest[2]], $8
    }' "$@")
display=
for pair in $pairs; do
    if [ -z "$display" ]; then
        display=$pair
    else
        name=$(id -nu "$pair" 2>/dev/null) || name="uid-$pair"
        echo "VTM:user $display $name"
        display=
    fi
done
# The Wolf helper sets its short process name after authorizing the display.
# Use the login UID and command name only. No private arguments are read.
ps -eo uid=,comm= 2>/dev/null | awk '$2 ~ /^vtm-wolf-10[2-5]$/ {print substr($2,10),$1}' |
while read -r display uid; do
    name=$(id -nu "$uid" 2>/dev/null) || name="uid-$uid"
    echo "VTM:user $display $name"
done
ip -o -4 addr show dev tailscale0 up 2>/dev/null |
    awk '$2 == "tailscale0" && $3 == "inet" {split($4, a, "/"); print "VTM:tailscale", a[1]}'
echo VTM:done
""".replace("LOOKUP", lookup)


def parse(output: str, displays) -> dict[int, tuple[str, ...]]:
    viewers = {disp: set() for disp in displays}
    for line in output.splitlines():
        if line == "VTM:done":
            return {d: tuple(sorted(users)) for d, users in viewers.items()}
        match = re.fullmatch(r"VTM:user ([0-9]{1,5}) ([A-Za-z0-9_][A-Za-z0-9_.-]{0,63})", line)
        if match and int(match[1]) in viewers:
            viewers[int(match[1])].add(match[2])
    raise ValueError("Incomplete list of connected users")
