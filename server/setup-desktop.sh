#!/bin/bash
# Configure the four running X11 desktops used by ports 6002–6005.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
cd -- "$(dirname -- "$0")"
if (( EUID == 0 )); then
    echo "Start setup as the desktop owner. It will request sudo for installation." >&2
    exit 1
fi
auth="$HOME/.Xauthority"
args=(--user "$(id -un)")
bind=
plan=false
rustdesk=false
tailscale=false
direct=false
while (( $# )); do
    case "$1" in
        --plan) plan=true ;;
        --autostart) args+=(--autostart) ;;
        --tailscale) tailscale=true ;;
        --rustdesk) rustdesk=true ;;
        --direct) direct=true ;;
        --bind) bind="${2:?Missing private IPv4 address}"; shift ;;
        --user) args+=(--user "${2:?Missing additional authorized SSH login}"); shift ;;
        --authority) auth="${2:?Missing path to the Xauthority file}"; shift ;;
        *) echo "Usage: bash server/setup-desktop.sh [--plan] [--autostart] [--tailscale | --rustdesk | --direct | --bind IP] [--user EXTRA_LOGIN] [--authority PATH]"
           exit 2 ;;
    esac
    shift
done
# Choose the signed-in VPN interface, never the default LAN or a public listener.
if ! "$direct" && ! "$rustdesk" && [[ -z "$bind" ]]; then tailscale=true; fi
if "$tailscale"; then
    if "$rustdesk" || "$direct" || [[ -n "$bind" ]]; then
        echo "Use --tailscale by itself. It already includes the RustDesk backup." >&2
        exit 2
    fi
    args+=(--tailscale)
    bind=127.0.0.1
    echo "Tailscale mode. Wolf uses tailscale0 for native video and loopback for the RustDesk backup."
elif "$rustdesk"; then
    if "$direct" || [[ -n "$bind" ]]; then echo "Omit --direct and --bind when using RustDesk." >&2; exit 2; fi
    args+=(--rustdesk)
    bind=127.0.0.1
    echo "RustDesk mode. Wolf will listen only on the server loopback interface."
fi
args+=(--all-displays "$auth")
bash ./install.sh --plan "${args[@]}"
if "$plan"; then exit 0; fi
if [[ -z "$bind" ]]; then
    echo "Choose the server IPv4 address reachable from the client on a trusted LAN or VPN."
    ip -o -4 addr show up scope global | awk '$2 !~ /^(br-|docker|veth)/ {split($4,a,"/"); print "  " $2 "   " a[1]}'
    while [[ -z "$bind" ]]; do
        read -r -p "Server IPv4 (or rerun with --rustdesk for SSH video): " bind || exit 1
        if [[ -z "$bind" ]]; then echo "An address is required in direct mode."; fi
    done
fi
echo "Each listed login will have full access to the four desktops. Existing VNC services will keep running."
printf 'Wolf configuration: %q ' "$bind"
printf '%q ' "${args[@]}"
printf '\n'
if [[ -d /etc/vtm-wolf/users ]]; then
    echo "An existing Wolf configuration will be replaced. Include every authorized login. Active streams will stop."
    read -r -p "Type REPLACE to continue: " confirm
    [[ "$confirm" == REPLACE ]] || exit 1
fi
sudo bash ./install.sh --bind "$bind" "${args[@]}"
for display in 102 103 104 105; do
    if [[ ! -r "/etc/vtm-wolf/users/$(id -un)/$display.json" ]]; then
        echo "The Wolf profile for display $display is not readable." >&2
        exit 1
    fi
done
if "$tailscale"; then
    echo "All four profiles verified. Open Tailscale in the manager and leave the stream on Auto."
elif "$rustdesk"; then
    echo "All four profiles verified. Select RustDesk backup and Wolf only in the manager."
else
    echo "All four Wolf profiles passed verification. Select Wolf only with a direct route."
fi
