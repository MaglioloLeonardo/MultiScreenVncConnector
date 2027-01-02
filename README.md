# VNC Tunnel Manager

**4.1.0** streams Linux X11 desktops to Windows and Linux. Manager displays
`102`–`105` can show X11 `:2`–`:5` or a custom set of desktops.
Multiple viewers can work on the same applications with shared or independent input.

Download the [Windows x64 client](https://github.com/MaglioloLeonardo/MultiScreenVncConnector/releases/latest/download/VNC.Tunnel.Manager.exe)
or the [Linux x64 client](https://github.com/MaglioloLeonardo/MultiScreenVncConnector/releases/latest/download/vnc-tunnel-manager).
Each portable file includes the Moonlight receiver, HEVC decoder, SSH client, built-in Tailscale, UDP support
and viewer. You do not need a separate Moonlight application or a GitHub token.
Keep the connection file private and separate from the download.

1. On the display host, follow the [Wolf setup guide](server/README.md). Grant each person
   a separate SSH login and set up only the screens everyone in the group can access.
   For existing desktops `:2`–`:5`, the [optional boot service](server/README.md#start-wolf-after-the-desktops-at-every-boot)
   waits for all four authenticated displays before starting Wolf.
2. If the administrator has set up [server registration](server/README.md#register-the-built-in-client),
   import your own connection file under **Required programs…**. Enter your SSH
   and RustDesk passwords when prompted. For an existing 4.0 profile, open
   **Tailscale…**, select **Use built-in Tailscale with server registration** and save.
   Alternatively, sign in with the system [Tailscale](https://tailscale.com/download)
   client and select a device under **Tailscale…**.
3. Keep **RustDesk backup** checked for first registration and recovery. Select
   **Auto** and click **Open screen**. Verify the SSH fingerprint with the server
   administrator. The row shows the active video route and connected users.

| Available connection | Auto video order |
| --- | --- |
| Tailscale | Wolf · Tailscale UDP → VNC · Tailscale UDP → VNC · SSH |
| RustDesk backup | Wolf · RustDesk → VNC · SSH |
| Direct LAN or VPN with no RustDesk backup | Wolf · UDP → VNC · UDP → VNC · SSH |

The [VNC UDP fallback](server/UDP.md) uses authenticated H.265 packets. A blocked video
port keeps controls and fallback video on the existing SSH connection. VTM can use RustDesk to reach SSH for first registration or if the VPN is unavailable.
Client updates leave the server services, firewall and desktops alone.

## GitHub updates

The program checks the public [MultiScreenVncConnector repository](https://github.com/MaglioloLeonardo/MultiScreenVncConnector)
at every start. No GitHub account, token or configuration is needed. The updater ignores any
GitHub credentials saved by earlier versions or set in the environment.

**Later** and closing the question keep the reminder for the next start.
**Skip this version** suppresses just that version.
**Update…** always checks again, including a skipped version. Installing restarts the program.
If you have tunnels open, you can still cancel before they close.

During a manual check or installation the status panel shows each step and the amount received.
It shows the percentage when GitHub supplies the file size. **Cancel** stops the update without
replacing your files. A transfer with no progress for 30 seconds stops so you can retry.
If GitHub temporarily limits checks, you can also use the [release downloads](https://github.com/MaglioloLeonardo/MultiScreenVncConnector/releases/latest).
Close the program before replacing an executable manually.

- When started with Python, the program reads `version.py` from `main` and downloads the ZIP of
  that same commit. It replaces the runtime modules and bundled tools. Use a separate installation
  for local development because an update replaces edits to those files.
- The standalone program looks for the latest stable GitHub release. It checks the asset's length
  and SHA-256 against the metadata supplied by GitHub. On Windows, PowerShell waits for the old
  executable to close and replaces it.

The program needs write access to its installation folder. It stages the download and checks
that the new version starts before replacing any files. Settings, passwords, fingerprints,
display names, `connection.json` and the Python environment stay in place.

## The file with the server's data

It is called **`connection.json`** and whoever runs the server gives it to you. The program asks for it the first
time, just once: **Choose the file…**. It also takes it by itself if it finds it in its own folder. It remembers
what is inside, with the passwords encrypted, so then you can delete the file or keep it somewhere safe.

If the address or a password changes, load the new file from **Required programs…**, under "The server's data".

For VTM 4.1, give each person a profile like this. Use the actual SSH port on the
display server. The first import prompts for the passwords locally.

```json
{
    "host": "server.example.com",
    "ssh_port": 22,
    "users": ["anna"],
    "rustdesk_id": "123456789",
    "ask_passwords": true,
    "tailscale_enroll": true
}
```

With `ask_passwords` enabled, VTM ignores password fields in the file. The
imported profile uses the normal [Windows](#starting-on-windows) or
[Linux](#starting-on-linux) credential storage. Keep the profile private.
Leave out `tailscale_enroll` to keep the 4.0 system VPN behavior.

The older format with passwords is also supported (`connection.example.json`).

```json
{
    "host": "server.example.com",
    "tailscale_host": "",
    "tailscale_enroll": true,
    "media_host": "",
    "ssh_port": 22,
    "users": ["anna", "bob"],
    "password": "the SSH password",
    "rustdesk_id": "123456789",
    "rustdesk_password": "the permanent password of RustDesk on the server"
}
```

- Optional `tailscale_host` selects one device by Tailscale IPv4, device name or full MagicDNS name.
  Leave it empty for automatic matching. **Tailscale…** also lets you select the device.
- Set `media_host` to a separate LAN or VPN address when the direct video route differs from `host`.
  Leave it empty to use `host` for direct video. Tailscale and RustDesk ignore this video override.
- `users`: the user names the program suggests, the usual one first. Others can be added in the window.
- `password`: every user starts with this one. Its first 8 characters are also the VNC password of the displays.
- `rustdesk_id`: empty, or left out, to do without RustDesk. Its password is not the SSH one.

**A file containing passwords can grant access to the server.** Git ignores it: do not add it to the repository, and do not send it
together with the program.

## Starting on Windows

Double-click **`VNC Tunnel Manager.exe`** (GitHub puts dots in place of the spaces: the name does not matter). To use
it on another PC, copy it there with the file of the server's data.

| Needed | If it is missing |
|---|---|
| Python, PyAV, pygame-ce | Not needed: they are inside the exe |
| plink (PuTTY) | Inside the exe; if the PC has a newer one, that one is used |
| Tailscale | Built in for registered connections. The system client is optional |
| RustDesk | Inside the exe, nothing to install. **Required programs…** also says whether you are signed in |
| TightVNC Viewer | Optional for standard VNC with the toolbar and both pointer options off and the default shortcut. If absent, the built-in viewer handles this mode too |

The first time, Windows may show "Windows protected your PC", because the exe has no digital signature:
"More info", then "Run anyway".

## Starting on Linux

The file is **`vnc-tunnel-manager`**, for 64-bit Intel and AMD PCs with Ubuntu 22.04, Linux Mint 21, Debian 12 or
later. It also starts on Fedora 43. Plink, RustDesk and the viewer are bundled.
Built-in Tailscale needs no system installation on the viewing PC.

After copying it to a PC, allow it to run, once. From a terminal in its folder:

```
chmod +x vnc-tunnel-manager
./vnc-tunnel-manager
```

or with the mouse: right-click, Properties, and turn on "Executable as Program" (the words change with the desktop).
From then on a double click opens it. Keep it on the PC's own disk: many USB sticks do not let programs run.

RustDesk uses some libraries that every normal desktop has. On a reduced system the program says which one is
missing; this puts them in place: `sudo apt install libgstreamer-plugins-base1.0-0 libgtk-3-0 libegl1`.

It works like the Windows one, except that:

- without compression the display opens in the program's own window, not in TightVNC;
- the passwords go in the desktop's keyring. Without a keyring they go in the settings file, which
  only your user can read;
- signing in to RustDesk opens a second RustDesk window, which closes by itself at the end.

## Full screen controls

Choose **Full screen controls…** beside Speed. Click **Change shortcut** and press
a key combination, F1–F24 or Esc. **Default** restores Ctrl+Alt+Enter. The shortcut
toggles the focused viewer, including in view-only mode. The buttons minimize the
viewer without disconnecting or switch between full screen and the previous window.

The toolbar starts at the bottom right. Drag the dotted grip to move it. Each display
remembers its own position on this computer, relative to the window size.
**Reset toolbar positions** restores the starting positions. After two seconds of
inactivity, the bar can collapse to a small button. Hover to expand it at full opacity.
You can turn off collapsing, change the size or set idle opacity from 20% to 100%.
Changes are saved automatically and apply to open built-in viewers. Local controls
are never drawn on the remote screen.

On Windows the built-in viewer is also used for uncompressed screens when the
toolbar, a custom shortcut or either pointer option is active. Enabling these
controls replaces an open external viewer. To use TightVNC again, hide the toolbar,
restore the default shortcut, turn both pointer options off and reopen an
uncompressed display. TightVNC uses its own shortcuts.

## User name

The first time you connect, the program asks which user name to use on the server: one of those in the
server's data, or another one that you type. It remembers the answer. To change it, use the list at the top of the window,
which can also add names, remove the added ones and set a user's password. Changing user reconnects the
open tunnels.

Every user starts with the password in the server's data. If the server refuses it, the program asks for
the right one and remembers it. On Windows it is encrypted: only your account on this PC can read it.

## Opening a display

**Open screen** opens the SSH tunnel and the viewer. Choose a **Video mode** for
one row or use **Set all displays** to apply a single choice to every row. The line
below each menu shows the planned connection before opening and the actual route
once connected. If Wolf is unavailable, **Auto** can show **VNC · SSH** through
RustDesk or **VNC · UDP** followed by **VNC · SSH** on a direct connection.

Each display remembers its choice. Upgrading keeps the previous transport for
displays that used H.265 and selects **Classic VNC** wherever H.265 was off.
Selecting **Wolf only** always enables H.265 for that row. A mode change reopens
only the affected screens in place. **Line speed** applies to all displays.

| Setting | Video | Keyboard, mouse and clipboard |
| --- | --- | --- |
| Auto (default) | Wolf first. VNC over SSH for RustDesk, or UDP then SSH for direct connections | Follows the active route |
| Wolf only | GameStream via Moonlight, HEVC, 60 fps requested. Asks before a one-time VNC fallback | Ordered SSH input and X11 clipboard while using Wolf |
| VNC · UDP | FFmpeg HEVC at 30 fps over authenticated, encrypted UDP with SSH fallback | RFB through SSH, with independent input over SSH |
| VNC · SSH | FFmpeg HEVC at 30 fps through SSH | Same controls as VNC with UDP |
| Classic VNC | Standard RFB images through SSH | RFB through SSH, with optional independent input |

Wolf captures the desktop at its configured size. GameStream handles video packet loss
and keyframe requests. The manager uses the same local viewer on both platforms to
keep the toolbar and independent input consistent. Wolf negotiates silent audio.
There is no desktop sound or gamepad forwarding.

For direct video the manager gets per-login, per-display credentials over verified SSH
and checks the Wolf server certificate before launching the selected desktop.
In RustDesk mode Moonlight runs on the Linux display server and sends framed
HEVC over a separate pinned SSH connection. No video port needs to be reachable
from the client. The row shows **Wolf · RustDesk**. The video keeps its original
encoding. RustDesk's TCP tunnel can add latency during packet loss.

**Use direct Wolf only on a trusted network.** RTSP and video need a protected route. The client accepts
private IPv4 addresses, the shared VPN range `100.64.0.0/10` and loopback.
Keep the Wolf ports off the public Internet. See [server networking](server/README.md).
A successful TCP tunnel alone does not establish a UDP route.

For VNC compression the server tries FFmpeg's `hevc_nvenc`, `hevc_vaapi` and
`libx265` encoders in order. If the SSH login lacks access to a VNC desktop,
the manager can retry capture as its configured owner. The SSH tunnel stays yours.
When compressed routes fail, Auto offers to open standard VNC. Choose **Wolf only**
to diagnose Wolf. If setup is missing, the prompt lets you use SSH video for this session and preserves your selection. The title shows the active route, frame
rate and received video bitrate.

| Line speed | H.265 target limit | FFmpeg quality setting |
|---|---|---|
| Slow | 8 Mbit/s | 23 |
| Normal | 15 Mbit/s | 21 |
| Fast | 30 Mbit/s | 19 |

## Who is viewing a display

**Viewing** lists SSH accounts using the Wolf input helper or an established VNC
connection. The Wolf check uses the process UID and short name reported by `ps`.
Treat this list as a presence indicator. Visibility depends on server permissions.
One account can appear on several displays and several accounts can appear on one display.
A tunnel on its own does not count. Two people using the same login appear under one name.

Once you have chosen an account and confirmed the host key, a short SSH command checks all four
displays at startup, every 5 seconds and after a screen opens or closes. If a check is still
running, the program skips that interval. It uses the active SSH route, including RustDesk,
or tries the direct address if there is no open tunnel. This check never starts RustDesk.
A refused login pauses checks until you reconnect or change credentials.

The Linux server must allow SSH commands and expose the local IPv4 and IPv6 socket tables in
`/proc/net` to the account. The command uses `awk` and `id` to identify the owners of the
connections to localhost. A proxy or shared SSH account can hide the actual viewer's identity.
**No viewers** means the check returned no matching connections. **Viewers unavailable** means it failed.

**Show remote cursor** shows the shared server pointer alongside your local pointer. On both
Windows and Linux, it reopens the screens in place using the built-in viewer. This works with
H.265 and with ordinary VNC when the server draws the cursor into the image. Turning it off
allows TightVNC for uncompressed screens on Windows when the toolbar is off and the shortcut is the default. The server still has one shared pointer
and you see its latest position regardless of which user moved it.

## Using several mice on the same display

Turn on **Independent pointers** for each user who needs a separate mouse and
keyboard. Other users can keep the setting off and use the shared pointer.
One click switches all open screens in place. The setting is off initially
and is remembered. The built-in viewer handles both H.265 and ordinary VNC on Windows
and Linux. Turning the option off restores the previous **Show remote cursor** setting.

Your own pointer stays local. The other participants in this mode appear as colored arrows
with compact name tags. A number appears only for duplicate names. A ring indicates
a pressed button. **View only** displays these arrows without sending input.

When two users click controls in the same window, the independent pointer can wait
up to 100 ms for a competing click to finish. Separate windows still accept
simultaneous drags. If a button disappears during the wait, the viewer cancels the
click to avoid activating the window underneath. Reopen connected viewers after
updating so they start the new input helper. The input helper travels over SSH. Wolf needs the one-time setup above.

Each interactive independent viewer has a paired X11 pointer and keyboard. Click a window before
typing. Moving over another window or scrolling leaves the keyboard on the window you
clicked. Mouse events, keyboard shortcuts and text use the same ordered SSH channel.
If the remote keyboard layout cannot type a character, the viewer shows a warning.

The clipboard is shared. Some window managers and applications use a single focus,
capture input exclusively or allow a single drag. Separate applications can work
better than two fields in one application in those cases.

The remote Linux display must support XInput 2 with multiple master pointers and XTEST.
It needs Python 3.8 or later and the X libraries (`python3 libx11-6 libxi6 libxtst6` on
Debian or Ubuntu). The SSH account needs access to that X11 display. For VNC,
the viewer may retry as the display owner if that account is already configured.
Use a tunnel opened by the manager with a verified host key and plink 0.77 or newer.
A native Wayland session or a VNC-only endpoint cannot provide these devices.

The viewer runs a temporary command over SSH. It sends input events and reads the names,
positions and pressed buttons of participating pointers on that display. The command
opens no listening port. Closing a viewer removes its device. If the link goes silent,
the command exits after 15 seconds without input or a heartbeat. Losing this channel
suspends both keyboard and mouse input. Reopen the display to retry or turn off
**Independent pointers** to use the shared controls again.

## Other controls

- **Open tunnel** opens only the tunnel.
- **⋯** names the display, restarts the tunnel and copies the local address.
- **View only** sends neither mouse nor keyboard. **Full screen** opens the screens full screen.
- **Fit to monitor** shrinks displays larger than your monitor. Without it, TightVNC keeps them at
  full size with scroll bars, and on Linux the picture moves with the mouse.
- **Show log** holds plink's messages, useful when something goes wrong.
- **Auto reconnect** is off for new users. Turn it on to restore the
  tunnels and screens after a connection loss. Existing preferences are preserved.
- Closing a tunnel, or the window, also closes its screens.

On the **first connection** from a PC the program shows the server's fingerprint and asks you to confirm
it. If you can, compare it with what this prints on the server:
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. If it ever changes, the program warns you before
sending the password.

## How SSH reaches the server

### Built-in Tailscale

VTM starts a private [tsnet](https://pkg.go.dev/tailscale.com/tsnet) node for
the application. An existing system VPN can still work independently. If the
system VPN already reaches the server, VTM can use it without registration.
Otherwise the first verified SSH connection obtains a single-use key from
the [registration service](server/README.md#register-the-built-in-client).
No Google login, OAuth secret or reusable VPN key is distributed to viewers.

VTM stores private node state under `devices/` in its data directory, separately
for each server, SSH fingerprint and login. Keep that directory private. All four
displays share the node. **Tailscale…** shows its name when connected. Use
**Check path** to distinguish direct UDP from a relay. Restarting VTM reuses
the node. A failed restore falls back without requesting a new key.
If your network requires device approval, ask the administrator to approve
the new `vtm-…` machine and retry. The log shows registration failures.
Source installations fetch the matching network helper from the GitHub release
on first use and check its SHA-256 digest. The portable builds include it.

### System Tailscale

Open **Tailscale…**. **Download** opens the official installer page if the service
is missing. **Connect** requests a normal sign-in through the installed client.
On Linux, if the service requires administrative access, run `sudo tailscale up`
in a terminal, complete sign-in and click **Refresh**. Each user can use their
own Tailscale identity. The administrator can [share just the display host](https://tailscale.com/docs/features/sharing).
You still need your usual SSH account. No Tailscale auth keys, passwords or
browser cookies belong in the connection file.

The client reads the [local device list](https://tailscale.com/docs/reference/tailscale-cli)
in the background. Automatic matching uses exact, unambiguous names and addresses.
An existing client can connect through RustDesk once. During the next successful viewer
check the verified SSH server advertises its Tailscale address. The manager remembers
it with the accepted host fingerprint for future connections. Changing the fingerprint
invalidates this association. A manually selected device always takes priority.
No device list is uploaded or saved. The local service manages account persistence.
If access expires, sign in again. For a dedicated Windows machine, see
[Run unattended](https://tailscale.com/docs/how-to/run-unattended).

Every new tunnel tries the Tailscale device, first on SSH port 22, then the
configured port. A group of simultaneous requests shares the probe for five seconds.
Existing streams stay on their original path. Use **Restart tunnel** or
**Save and reconnect** to switch immediately. A refused password or changed
host key stops the login. **Auto reconnect** remains optional and off by default.

**Check path** runs a short Tailscale ping to the selected device. A UDP video label
describes the application transport. The underlying [Tailscale connection](https://tailscale.com/docs/reference/connection-types)
may use a relay while negotiating or when a direct connection is impossible.
The test reports the last observed path. A successful ping alone does not test SSH
or Wolf port permissions.

### RustDesk backup

**RustDesk backup** is enabled by default for connections with a RustDesk ID.
The client can reuse a RustDesk tunnel on local port 2222 or start its bundled
RustDesk and forward SSH through it. The Wolf relay and VNC over SSH keep video
inside that tunnel. **VNC · UDP** uses H.265 over SSH while on RustDesk.
Clear the checkbox to allow the configured direct SSH address as the fallback
instead. Changing the checkbox reconnects active tunnels.

One RustDesk serves all the displays and closes with the last tunnel. Used this way, it does **not** let
anyone control this PC. If it has to ask you something, its window appears by itself; **Show RustDesk**
brings it up at any time.

**Signing in to RustDesk.** RustDesk's public servers only let you connect after a free sign-in, once per
PC. The program says so and opens RustDesk, which speaks the language of your system: click the blue Login
button in the middle of its window, then Continue with Google, GitHub or Microsoft, and finish in the
browser. The program then reconnects by itself.

**On the server**, once:

- RustDesk running, better if installed as a service so that it starts with the computer;
- a permanent password (the one-time password changes after each session);
- "Enable TCP tunneling" in the security settings: normally already on;
- no mandatory click to accept, and no two-factor authentication.

## Connection parameters

Address, SSH port, user names, passwords and RustDesk's ID come from the server's data. The displays and their
local ports, `6002`–`6005`, are at the top of `vnc_tunnel_manager.pyw`. Display `:101` has been removed.
The manager leaves any personal RustDesk forward on port `6001` alone.

While RustDesk is in use, other programs of the same user can read its password: RustDesk only accepts it on its
command line.

## What it writes on the PC

- `%APPDATA%\VncTunnelManager\settings.json`: the server's data, with the passwords encrypted, and everything
  you choose, saved at once: user name, video mode of each display, speed, checkboxes, names, place and size
  of the window, whether the log is shown, and the server's fingerprint. The exe cannot write inside itself, so
  this file is its memory: a new version of the exe finds it there. Delete it to start afresh: the program
  will ask for the file with the server's data again.
- `%LOCALAPPDATA%\VncTunnelManager`: RustDesk unpacked, about 80 MB, only if it was needed.
- `%APPDATA%\RustDesk`: RustDesk's settings, with the tunnels to the server. If you already use RustDesk,
  the rest of your settings stays as it is.
- A PuTTY session named `VncTunnelManager`: it checks the line every 30 seconds.

On Linux: `~/.config/VncTunnelManager` (settings), `~/.local/share/VncTunnelManager` (RustDesk unpacked, about
90 MB, and the PuTTY session) and `~/.config/rustdesk` (RustDesk's settings).

The viewer writes a small `stream-<display>.status` file next to the settings.
It contains a random viewer ID and a route code. Source installations also cache
the receiver and optional wheels under the user's application data directory.

## Running the code

For development use Python 3.10+ with Tk and pip. On Windows run
`Start VNC Tunnel Manager.cmd`. On Debian or Ubuntu you can use a private environment.

```sh
sudo apt install python3-tk python3-venv
python3 -m venv ~/vtm
~/vtm/bin/pip install av pygame-ce cryptography
~/vtm/bin/python vnc_tunnel_manager.pyw
```

Source installations try to install missing binary wheels in a private directory on
first use. For Wolf, build the [native receiver](native/BUILD.md) locally or let the
viewer download the matching x64 receiver from the tagged public GitHub release.
The viewer verifies the release digest and runs an offline self-test before caching it.
Portable downloads include the receiver and Python libraries for offline use.

## Building the programs

Follow [native build prerequisites](native/BUILD.md) first. Both packaging scripts
build and test the pinned Moonlight receiver, then include it, the notices, its
corresponding source archive and the SSH helpers. Use a clean checkout with Go 1.21 or newer on PATH. The packaging scripts
run `python connector/build.py` with Go 1.27.4 and verify the pinned modules.
Run `cd connector && go test ./...` to exercise two local nodes and a restart.

### Windows x64

Use Visual Studio 2022 and PowerShell with Python 3.12 and vcpkg.

```powershell
& "$env:VCPKG_INSTALLATION_ROOT\vcpkg.exe" install openssl:x64-windows-static expat:x64-windows-static
python -m pip install pyinstaller av pygame-ce cryptography
.\windows\check.ps1
```

### Linux x64

Build on Ubuntu 22.04 for compatibility with newer systems.

```sh
sudo apt install python3-venv python3-tk libpython3.10 binutils build-essential cmake git libssl-dev libexpat1-dev
sh linux/build.sh
./vnc-tunnel-manager --check-install 4.1.0
```

The build uses `linux/tools`. To rebuild plink from PuTTY source see `linux/build_plink.sh`.

### Publishing

Set `VERSION` in `version.py` and build both programs from the same commit.
Keep `--check-install VERSION` compatible with older updaters. Publish a stable
GitHub release tagged `vVERSION` with these filenames.

* `VNC.Tunnel.Manager.exe` and `vnc-tunnel-manager`
* `vtm-moonlight.exe` and `vtm-moonlight-linux-x64` from `native/dist`
* `vtm-network.exe` and `vtm-network-linux-x64` from `connector/dist` with the platform license notices
* `native/build/vtm-moonlight-source.zip` and the platform license notices
* The server files under `server/` and checksums for the release assets

## Tests

See [Wolf integration tests](server/README.md#disposable-test-host) and
[UDP streaming tests](server/UDP.md). Run real desktop tests on disposable machines.

```
python -m unittest discover -s tests
```

They use the real plink, TightVNC and RustDesk against pretend servers on `127.0.0.1`, and never contact
your server. On Windows, close RustDesk before running them. The compression tests are skipped without PyAV
and pygame-ce. On Linux there is also `python3 linux/test_system_linux.py`, which needs Xvfb and openbox.

The optional simultaneous input tests generate real clicks and drags. Run them only on a
disposable X server with Xvfb, xauth, xinput, xdotool and Python 3 with Tk installed.

```
VTM_TEST_MPX=1 PYTHONPATH=tests:. xvfb-run -a python3 -m unittest -v test_mpx
```

The mixed-mode tests also use a disposable TigerVNC server with TCP disabled.
Set `VTM_TEST_VNC_SOCKET` to that server's private RFB Unix socket to include them.
The tests count actual button activations as well as pointer events.

## Licences

PuTTY is under the MIT licence; the Linux copy of plink has three small changes, written in
`linux/build_plink.sh`. RustDesk 1.5.5 is included unmodified under the AGPL v3. PyAV (with FFmpeg)
and pygame-ce (with SDL) are included unmodified under the BSD, GPL/LGPL and LGPL licences. Texts, origin
and source code: `RUSTDESK-NOTICE.txt` and `VIDEO-NOTICE.txt` in `tools`.


The separate Moonlight helper and its modifications are under GPLv3. See
[native/NOTICE.txt](native/NOTICE.txt), the platform notices and
`vtm-moonlight-source.zip` attached to the same release. Wolf is pulled by digest
on the Linux host. The server package contains the configuration and installer.
