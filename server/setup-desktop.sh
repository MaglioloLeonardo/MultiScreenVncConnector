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
while (( $# )); do
    case "$1" in
        --plan) plan=true ;;
        --bind) bind="${2:?Missing private IPv4 address}"; shift ;;
        --user) args+=(--user "${2:?Missing additional authorized SSH login}"); shift ;;
        --authority) auth="${2:?Missing path to the Xauthority file}"; shift ;;
        *) echo "Usage: bash server/setup-desktop.sh [--plan] [--bind IP] [--user EXTRA_LOGIN] [--authority PATH]"
           exit 2 ;;
    esac
    shift
done
args+=(--all-displays "$auth")
bash ./install.sh --plan "${args[@]}"
if "$plan"; then exit 0; fi
if [[ -z "$bind" ]]; then
    echo "Choose the server IPv4 address reachable from the client on a trusted LAN or VPN."
    ip -o -4 addr show up scope global | awk '{split($4,a,"/"); print "  " $2 "   " a[1]}'
    read -r -p "Server IPv4 (127.0.0.1 for local testing only): " bind
fi
[[ -n "$bind" ]] || exit 1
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
echo "All four Wolf profiles passed verification. Select Wolf only in the manager to test the direct connection."
