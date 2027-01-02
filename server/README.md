# Wolf on the Linux display server

Install this once on the Linux machine that owns the X11 screens. The manager
can then open a screen directly through [Wolf](https://github.com/games-on-whales/wolf)
and its bundled Moonlight receiver. Each Wolf app captures one existing desktop
with [GStreamer ximagesrc](https://gstreamer.freedesktop.org/documentation/ximagesrc/index.html).
SSH carries credentials, mouse and keyboard input, pointers and clipboard text.
The stream carries HEVC video and silent audio. No VNC server or PIN entry is
needed for this mode. [The separate UDP option](UDP.md) uses FFmpeg.

**Grant access only to people who may fully control every listed screen.**
All paired users can launch any app in this Wolf instance. A shared X11 cookie
allows reading the screen and clipboard and sending input, including to other
users' windows. View-only mode in the client cannot enforce server permissions.
Keep unrelated trust groups on separate hosts. Use a distinct SSH login per
person. A login can open multiple displays concurrently and has one Wolf
session per display.

## Use Tailscale with RustDesk backup

Install [Tailscale](https://tailscale.com/download/linux) on the display host.
Sign in with `sudo tailscale up` if needed. Confirm that `tailscale ip -4`
reports a private VPN address and that the Linux `tailscale0` interface is up.
Keep the existing OpenSSH service. The manager uses the same SSH host key and
user logins across both paths. It does not require the separate Tailscale SSH feature.

Use the [latest server ZIP](https://github.com/MaglioloLeonardo/MultiScreenVncConnector/releases/latest),
including its Linux x64 receiver. Prepare the host as described below, then run
these commands from the extracted directory as the desktop owner. Replace `ben`
with the second trusted SSH login or omit `--user ben` for the owner alone.

```sh
bash server/setup-desktop.sh --tailscale --autostart --user ben
sudo systemctl is-enabled vtm-wolf-desktops.service vtm-wolf-tailnet.timer
sudo bash server/install.sh --check
```

The installer discovers the local Tailscale IPv4 address. It publishes Wolf only
there and on loopback. Tailscale clients use native GameStream video and the
RustDesk backup runs Moonlight locally via SSH. Keep RustDesk running with TCP
tunneling enabled if you want the backup. If Tailscale starts late, the SSH relay
can still start. The timer checks for a new VPN address approximately every
45 seconds. A new address triggers a gateway restart after all desktops are ready.
An unchanged address leaves active sessions alone.

For viewers with their own Tailscale login, grant access through your tailnet or
[share the machine](https://tailscale.com/docs/features/sharing) with another Tailscale user.
Limit access to the TCP and UDP ports below for trusted devices. For encrypted
[VNC video](UDP.md) also permit UDP 49020–49059 within the VPN. No public router
port forwarding is needed. The program does not change Tailscale access rules.
Select the server once in **Tailscale…** on the Windows or Linux client. Leave
**RustDesk backup** and **Auto** selected. **Check path** reports the current
VPN path. Use the actual video route shown below each display to check UDP playback.

## Register the built-in client

For VTM 4.1 viewers who do not have a Tailscale account, keep the server on
Tailscale as above. Each viewer needs a trusted SSH login with a Wolf profile.
Provide a reachable SSH route for the first connection, usually RustDesk with
TCP tunneling enabled. The server needs systemd with LoadCredential, Python 3,
OpenSSH, the `ip` command and outbound HTTPS to the Tailscale API.

1. As the desktop owner run `bash server/setup-enrollment.sh --plan --user ben --ssh-port 22`.
   Use your actual OpenSSH port. The owner is included automatically. Add
   `--user LOGIN` for every additional authorized account.
2. Merge the printed rule and tag owner into the [access policy](https://console.tailscale.com/admin/acls).
   Confirm that `tag:vtm-client` can reach only this server and the listed ports.
   Grants and ACLs are additive. A wildcard allow-all rule may still authorize
   other destinations. Review effective access before enabling registration.
3. Create an [OAuth client](https://tailscale.com/docs/features/oauth-clients)
   with **Auth Keys** write only, restricted to `tag:vtm-client`.
4. Run the same command without `--plan`. Confirm with `ALLOW` after reviewing
   access. Paste the client ID and secret only at the two hidden local prompts.
   Setup checks the token exchange and each account's socket permissions.
   It leaves Wolf and existing connections running.
5. Give each viewer a [password-free profile](../README.md#built-in-tailscale)
   and the SSH fingerprint through a trusted channel. The viewer imports it
   once, supplies their own credentials and verifies the fingerprint. If you
   require device approval, approve the new `vtm-…` node before use.

The local systemd socket starts at boot. Its service checks the caller's kernel
UID against the approved account name, UID and Wolf profile. The OAuth file is
root-only at `/etc/vtm-enroll/oauth.json`. The service reads a private systemd
credential and opens no network listener. An authorized account can request
a fresh single-use key for the fixed tag once per 30 seconds. An unused key
expires in ten minutes. The key travels over verified SSH directly to VTM.
The [tagged service node](https://tailscale.com/docs/features/tags) persists
across restarts according to your tailnet policy. No key is stored in the JSON
profile. The service grants no access to the viewing PC from the tailnet.

Check setup as each authorized login with
`/usr/bin/python3 -I /etc/vtm-enroll/enrollment.py --check`. A successful probe
prints `VTM:ready` and the server VPN address without issuing a key. Check
`systemctl status vtm-enroll.socket vtm-enroll.service` for startup failures.

To change the account list, rerun setup as the owner with `--reuse` and the
complete desired list of additional logins. To rotate the OAuth credential,
omit `--reuse`. To revoke access, remove registration rights and SSH access,
remove that user's VTM nodes in the Tailscale console and revoke any other
shared access. To stop all new registrations run
`sudo systemctl disable --now vtm-enroll.socket` and
`sudo systemctl stop vtm-enroll.service`. Existing devices remain registered
until revoked. Revoke the OAuth credential in Tailscale when retiring the service.

## Use Wolf through RustDesk

For a loopback-only gateway without native Tailscale video, download the **vtm-wolf-server** ZIP from the
[release](https://github.com/MaglioloLeonardo/MultiScreenVncConnector/releases/latest)
and extract it on the Linux x86-64 server. It includes the Linux receiver.
Use the host dependencies below. Run the following in the extracted directory
as the owner of the X11 desktops. Replace `ben` with the additional trusted
SSH login or omit `--user ben` to authorize just the owner.

```sh
bash server/setup-desktop.sh --rustdesk --autostart --user ben
sudo systemctl is-enabled vtm-wolf-desktops.service
sudo bash server/install.sh --check
```

This configures all four existing desktops, waits for them at boot and binds
the Wolf ports only to `127.0.0.1`. No LAN address, VPN or public UDP port
is needed. Keep RustDesk running on the server with TCP tunneling enabled.
On the client, load the connection with the RustDesk ID, enable **RustDesk backup**
and open a screen in **Auto** or **Wolf only**. A working relay shows
**Wolf · RustDesk**. The existing VNC services stay in place.

On the Linux host Moonlight negotiates with Wolf over loopback. A separate SSH
channel in RustDesk carries the length-prefixed HEVC frames and keyframe requests.
Keyboard, mouse and clipboard remain on the input channel. Each receiver runs as
the selected SSH user. In relay mode both the server and client TLS keys stay on the Linux host. The installer
checks the receiver digest and its self-test. A source checkout can use the
matching Linux release receiver in `native/dist/vtm-moonlight`. The release
also provides the receiver source archive and license notices.

## Prepare the host

Use 64-bit Linux with local SSH accounts, Python 3.10 or later, POSIX ACLs,
Docker Engine and the Docker Compose plugin. Install Docker following the
[Ubuntu](https://docs.docker.com/engine/install/ubuntu/) or
[Debian](https://docs.docker.com/engine/install/debian/) instructions.
Use Docker Engine 28 or later for loopback port isolation. From the project
root on the server, install the remaining packages.

```sh
sudo apt-get update
sudo apt-get install -y acl xauth x11-utils xinput libxi6 libxtst6 xclip \
  python3 python3-cryptography ffmpeg iproute2 procps
sudo docker compose version
```

**For direct Wolf use a trusted LAN or encrypted VPN.** The manager needs a private IPv4 route
to the published Wolf ports. Set the optional `media_host` in `connection.json`
if SSH uses a different address in manual direct mode. The low-level
`server/install.sh` binds to loopback by default for local testing. For a manual direct binding, specify a local
private interface address with `--bind`. Accepted ranges are the RFC 1918
private networks, CGNAT (`100.64.0.0/10`) and loopback (`127.0.0.0/8`).
Restrict access to trusted clients
at the VPN or network firewall. Docker [publishes ports through its own
rules](https://docs.docker.com/engine/network/port-publishing/). Do not rely on
a host firewall's default policy alone. Never forward these ports to the
public Internet. HTTPS verifies both certificates, but the video and RTSP
traffic need a trusted network.

| Inbound transport | Ports | Purpose |
| --- | --- | --- |
| TCP | configured SSH port | Pinned SSH login and controls |
| TCP | 47984, 48010 | Wolf HTTPS and RTSP |
| UDP | 47999, 48100, 48200 | Control, video and audio |

A TCP-only SSH tunnel needs the RustDesk relay described above for Wolf. Wolf's HTTP pairing port
47989 stays inside the Compose network. The installer leaves firewall rules,
SSH configuration and existing VNC services unchanged.

## Choose screens and accounts

Replace the example address, logins and cookie paths. The installer runs as
root, pulls the pinned Wolf image, installs configuration under
`/etc/vtm-wolf` and starts the `vtm-wolf` Compose project. Run it from a
trusted copy of this repository. It installs no keys in the repository.

### Set up all four existing X11 desktops

For VNC ports 6002–6005 backed by X11 `:2`–`:5`, run the following from the
project root as the desktop owner on the Linux server. The first command only
checks for local X11 sockets and matching MIT cookies. The second runs the
installer with sudo and defaults to Tailscale with a RustDesk backup. Use the complete
server release with its Linux receiver. Pass `--direct` for the interactive
IPv4 prompt or `--bind ADDRESS` to choose a trusted LAN or VPN address.

```sh
bash server/setup-desktop.sh --plan
bash server/setup-desktop.sh
```

| Manager | VNC port | X11 capture and input | Wolf application |
| --- | --- | --- | --- |
| 102 | 6002 | `:2` | VTM 102 |
| 103 | 6003 | `:3` | VTM 103 |
| 104 | 6004 | `:4` | VTM 104 |
| 105 | 6005 | `:5` | VTM 105 |

Setup uses `$HOME/.Xauthority` by default. Pass `--authority /absolute/path`
to select a different file. Setup grants access to the current account and
any additional SSH logins you list with `--user`. Every listed account gets
access to all four desktops. Include the complete list when rerunning setup.
If only a subset should be shared, use the manual installer below.

```sh
bash server/setup-desktop.sh --bind 10.8.0.5 --user ben
# Or specify every login explicitly, including the owner if needed.
sudo bash server/install.sh --bind 10.8.0.5 --user anna --user ben --all-displays "$HOME/.Xauthority"
```

The installer verifies every mapping before activating the gateway. It leaves
VNC and the desktops running. Select **Wolf only** to verify each row from a
client. If the login has no access, check the authorized account list. For a
missing profile check the mappings and rerun setup. Repeat after recreating an
external desktop if its X11 cookie or dimensions have changed. The optional
`xclip` package enables clipboard sync. FFmpeg is used for the VNC fallback.

### Start Wolf after the desktops at every boot

Run setup as the desktop owner while the desktops are running. The following
example also grants the SSH login `ben` full access to the four desktops.
Add other trusted logins with additional `--user` options. Use the same
static LAN or VPN address that clients use for `media_host` in direct mode.
Tailscale is the default. Use `--rustdesk` for loopback only or `--bind ADDRESS` for a static direct binding.

```sh
bash server/setup-desktop.sh --plan --user ben --autostart
bash server/setup-desktop.sh --user ben --tailscale --autostart
sudo systemctl is-enabled vtm-wolf-desktops.service
sudo bash server/install.sh --check
```

Setup starts and verifies Wolf immediately, then enables a systemd service for
future boots. If you already installed the gateway, include the complete list
of logins and type `REPLACE` at the prompt. Active streams will disconnect.
Setup retains the existing Wolf identities for unchanged logins and displays.

The service runs a root-owned copy under `/etc/vtm-wolf/boot`. It waits for
network, Docker and any scheduled VNC units. It then checks all four X11
sockets, their owner, authenticated display access, XTEST, XInput, dimensions
and authorization cookies twice, two seconds apart. A failed check resets the
sequence. If a desktop is late, systemd retries after ten seconds. Each boot
rebuilds the access files for the exact saved login names and UIDs before
starting Wolf. UID changes require the administrator to reconfigure access.
The installer switches the container to Docker's
[on-failure policy](https://docs.docker.com/engine/containers/start-containers-automatically/)
so Docker cannot race the readiness checks on reboot.

After reboot, inspect `sudo journalctl -b -u vtm-wolf-desktops.service`.
If the VNC desktops are recreated during a session, wait for them to reopen,
then use `sudo systemctl restart vtm-wolf-desktops.service` to refresh access.
This interrupts existing Wolf streams. Use
`sudo systemctl disable vtm-wolf-desktops.service` to disable future starts.
For Tailscale also run `sudo systemctl disable --now vtm-wolf-tailnet.timer`.
Run setup again with `--autostart` after installing a newer server package to
refresh the root-owned copy. Client updates leave server services alone.

### Docker Snap on Ubuntu

The installer detects `/snap/bin/docker` when it is the active Docker command.
The [confined Docker Snap](https://github.com/canonical/docker-snap) needs its
own paths. The installer places a root-only copy of the server configuration
in `/var/snap/docker/common/vtm-wolf/cfg` and uses
[systemd-socket-proxyd](https://manpages.ubuntu.com/manpages/noble/man8/systemd-socket-proxyd.8.html)
to relay the selected UNIX sockets into the adjacent `x11` directory. Each
`vtm-wolf-x11@<number>.socket` activates an unprivileged relay. The helper
opens no additional network ports. Per-login private keys stay outside the
container. The manual installer also accepts `--docker-snap` for this layout.

On Docker Snap, the first process enters the container's default AppArmor
profile and sets NoNewPrivs before launching the startup shell. Install
**build-essential** once on the Ubuntu host. Setup builds a static launcher
from [no-new-privs.c](no-new-privs.c), stores it under root ownership and
mounts it read-only. Boot does not invoke a compiler.
Applying the [kernel flag](https://docs.kernel.org/userspace-api/no_new_privs.html)
too early can block the transition from `snap.docker.dockerd` to
[`docker-default`](https://docs.docker.com/engine/security/apparmor/).
Setup checks the flag on the running supervisor. Keep AppArmor enabled.
If a previous installation failed at this transition, rerun setup with the
same login list and confirm replacement. This restarts only the Wolf stack.

To inspect or stop the gateway with Docker Snap, pass the Compose file on
[standard input](https://docs.docker.com/reference/cli/docker/compose/).

```sh
sudo cat /etc/vtm-wolf/compose.yaml | sudo docker compose -f - ps
sudo cat /etc/vtm-wolf/compose.yaml | sudo docker compose -f - logs --tail 80 wolf
```

To retire the relays after stopping Wolf, disable each selected socket and stop
its service. For example, for X11 `:3` run
`sudo systemctl disable --now vtm-wolf-x11@3.socket` and
`sudo systemctl stop vtm-wolf-x11@3.service`. Treat the private Snap copy of
the server configuration as sensitive when retiring the installation.

### Share running X11 desktops

Specify each manager screen and the absolute path to its Xauthority file.
By default screen 102 uses X11 display `:102`, and likewise for 103 through 105. For a virtual X server, check its `-auth` argument. You can pass the same
file for several displays. Only each selected display's MIT cookie is copied.
The server must enforce X11 access control and support XTEST and XInput.
Use even screen dimensions.

```sh
sudo bash server/install.sh --bind 10.8.0.5 --user anna --user ben \
  --display 102=/home/anna/.Xauthority --display 103=/home/anna/.Xauthority \
  --display 104=/home/ben/.Xauthority --display 105=/home/ben/.Xauthority
```

If a manager screen uses another X11 number, append `@<X11 number>` to
the manager number. For example, an existing VNC service on port 6002
may be using X11 `:2`. Confirm the display in its server command line.
This command captures `:2` and keeps the app name `VTM 102`, the profile
`102.json` and the manager's screen 102.

```sh
sudo bash server/install.sh --bind 10.8.0.5 --user anna --display 102@2=/home/anna/.Xauthority
```

Use a decimal X11 number from 0 through 65535 without leading zeros. Each
manager screen and each X11 display may appear only once. The installer uses
the actual X11 number for the cookie, capture and input. Only `--display`
accepts this mapping.

### Create a display without VNC

On a systemd host choose a free number from 102 through 105. Repeat
`--xvfb` for more screens. You can combine it with `--display` for other
numbers. The first login owns the new Xvfb processes. The installer creates
a private cookie for each screen, disables X11 TCP listening and enables
`vtm-xvfb-<number>.service` at boot.

```sh
sudo apt-get install -y xvfb x11-apps
sudo bash server/install.sh --bind 10.8.0.5 --user anna --user ben --xvfb 102=1920x1080
```

[Xvfb](https://manpages.debian.org/bookworm/xvfb/Xvfb.1.en.html) starts with
an empty screen. Launch your application or desktop as the intended login
with the environment below. For a quick visual test, keep this command running
while opening screen 102 in the manager.

```sh
sudo -u anna env DISPLAY=:102 XAUTHORITY=/etc/vtm-wolf/users/anna/Xauthority xclock
```

### Optional GPU encoding

The default configuration needs no GPU. For a higher frame rate, add
`--gpu vaapi` for Intel or AMD, or `--gpu nvidia` for NVIDIA. Both expect
the target GPU at `/dev/dri/renderD128`. NVIDIA also requires the proprietary
driver, DRM modesetting, a configured [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
and Compose 2.30 or later. This option grants Wolf access to all NVIDIA GPUs.
Wolf tries hardware encoders first and falls back to x264 and x265 if it
cannot find the hardware plugins. If initialization fails while streaming,
rerun the complete command without `--gpu`. Check the Wolf logs for the
chosen encoders.

## Verify and maintain

Installation checks every paired certificate, the exact app list, rejection
of an unpaired certificate, codec support and a real X11 capture from the
container. Repeat the checks at any time.

```sh
sudo bash server/install.sh --check
sudo docker compose -f /etc/vtm-wolf/compose.yaml ps
sudo docker compose -f /etc/vtm-wolf/compose.yaml logs --tail 80 wolf
```

Open the matching display in the manager with a provisioned login. Check the
image, pointer and clipboard. A missing `/dev/uinput` or Docker socket can
produce warnings in Wolf. VTM routes input through SSH and uses a process
runner. The container has no Docker socket, host input devices or privileged
mode. It mounts the X11 sockets and host configuration read-only.
Wolf opens its certificates and configuration for reading and writing, so
the container copies them to a private, writable tmpfs at startup. Changes
inside the container disappear on restart. The image digest in [compose.yaml](compose.yaml) targets the
[Wolf v7 configuration](https://github.com/games-on-whales/wolf/blob/1794ab4444981d4e03f71ab729f3a1d2cafcdf4b/src/moonlight-server/state/serialised_config.hpp).

* Reinstall with the **complete list** of users and displays after a resize,
  cookie change or account change. This replaces the generated configuration
  and restarts Wolf, disconnecting active streams. Existing X11 sessions
  remain running. If the new gateway fails to start or pass its checks, the
  installer restores the previous configuration and restarts the previous
  service if it was running. To avoid restoring revoked access, it skips
  rollback after `--rotate`, a changed bind address, a removed or reassigned
  login, or a removed or remapped screen. In those cases, or on first install,
  correct the error and rerun the complete command.
* Each authorized login can read its own
  `/etc/vtm-wolf/users/<login>/<number>.json` and `Xauthority` via a named
  ACL. The JSON contains its own private client key and the public server
  certificate. Only root and the Wolf container can read the server key.
  Keep these files private and out of logs, issues and release archives.
* Reinstalling preserves Wolf identities for unchanged logins and displays.
  Add `--rotate` to replace all Wolf keys and certificates. Rotate before
  their five-year expiry or if a client credential was exposed.
* To revoke access, remove the login from the command and rotate Wolf keys.
  Also replace X11 cookies and terminate the old X11 sessions so copied
  cookies and existing connections cease to work. For a managed Xvfb screen,
  retire it as shown below and rerun the installer with the remaining users.
  Revoke SSH access separately when appropriate.

To stop Wolf, run `sudo docker compose -f /etc/vtm-wolf/compose.yaml down`.
This retains keys, X11 sessions and their data. To retire a **managed** Xvfb
screen after saving all work, run the following for that screen only.
Stopping the X server closes its applications.

```sh
sudo systemctl disable --now vtm-xvfb-102.service
sudo rm /etc/systemd/system/vtm-xvfb-102.service /etc/vtm-wolf/xvfb/102
sudo systemctl daemon-reload
```

After stopping Wolf and retiring every managed screen, an administrator can
remove the dedicated `/etc/vtm-wolf` directory to delete local credentials.
Rotate any shared X11 cookies on externally managed displays separately.

## Disposable test host

For a loopback test install the same packages, including Xvfb, and run as a
non-root SSH user with sudo access. The unit tests generate temporary keys
and require no Docker daemon. The live test needs the [built Linux
receiver](../native/BUILD.md), Tk and the viewer's Python dependencies.

```sh
python3 -B tests/test_wolf_server.py
sudo bash server/install.sh --user "$USER" --xvfb 102=1280x720
VTM_TEST_WOLF=1 python3 -m unittest discover -s tests -p test_wolf_live.py -v
```
