#!/bin/bash
# Add VTM's local enrollment service without restarting Wolf, SSH or RustDesk.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
cd -- "$(dirname -- "$0")"
if (( EUID == 0 )); then
    echo "Start setup as the desktop owner. It will request sudo." >&2
    exit 1
fi
args=(--user "$(id -un)")
port=22
plan=false
while (( $# )); do
    case "$1" in
        --plan) plan=true ;;
        --reuse) args+=(--reuse) ;;
        --user) shift; args+=(--user "$1") ;;
        --ssh-port) shift; port="$1" ;;
        *) echo "Use --plan, --user LOGIN, --ssh-port PORT or --reuse." >&2; exit 2 ;;
    esac
    shift
done
[[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] && (( port <= 65535 )) || exit 2
ip=$(/usr/bin/python3 -I -c 'import runpy; print(runpy.run_path("enrollment.py")["address"]())')
echo "Tailscale access for VTM services"
echo "Merge the following into the existing policy at https://console.tailscale.com/admin/acls"
echo "Preserve your other rules. Check that no broader wildcard also allows these clients."
cat <<POLICY
{
  "tagOwners": { "tag:vtm-client": ["autogroup:admin"] },
  "grants": [
    {
      "src": ["tag:vtm-client"],
      "dst": ["$ip"],
      "ip": ["tcp:$port", "tcp:47984", "tcp:48010", "udp:47999",
             "udp:48100", "udp:48200", "udp:49020-49059"]
    }
  ]
}
POLICY
echo
echo "At https://console.tailscale.com/admin/settings/trust-credentials choose Credential, OAuth."
echo "Allow Auth Keys write only, restricted to tag:vtm-client."
echo "Paste the Client ID and secret only at the two hidden local prompts."
echo "VTM SSH fingerprint for client verification"
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
if "$plan"; then exit 0; fi
sudo /usr/bin/python3 -I ./enrollment.py --install "${args[@]}"
