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

**Use a trusted LAN or encrypted VPN.** The manager needs a private IPv4 route
to the published Wolf ports. Set the optional `media_host` in `connection.json`
if SSH uses a different address or a relay. The installer binds
to loopback by default for local testing. For remote use, specify a local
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

A TCP-only SSH tunnel cannot carry these UDP streams. Wolf's HTTP pairing port
47989 stays inside the Compose network. The installer leaves firewall rules,
SSH configuration and existing VNC services unchanged.

## Choose screens and accounts

Replace the example address, logins and cookie paths. The installer runs as
root, pulls the pinned Wolf image, installs configuration under
`/etc/vtm-wolf` and starts the `vtm-wolf` Compose project. Run it from a
trusted copy of this repository. It installs no keys in the repository.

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
