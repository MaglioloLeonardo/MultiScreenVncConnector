# VNC Tunnel Manager

Opens the SSH tunnels to the server and shows its displays `:102`–`:105`. For Windows and Linux.

The program is a single file for each system. Download it from the
[latest release](https://github.com/MaglioloLeonardo/MultiScreenVncConnector/releases/latest):
`VNC.Tunnel.Manager.exe` for Windows, `vnc-tunnel-manager` for Linux. Neither of them knows the server: the
address and the passwords are in a separate file.

The manager uses a dark theme on Windows and Linux. It shows the installed version next to
the title. Native system dialogs may follow the desktop theme.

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

This is what it looks like (`connection.example.json`):

```json
{
    "host": "server.example.com",
    "ssh_port": 22,
    "users": ["anna", "bob"],
    "password": "the SSH password",
    "rustdesk_id": "123456789",
    "rustdesk_password": "the permanent password of RustDesk on the server"
}
```

- `users`: the user names the program suggests, the usual one first. Others can be added in the window.
- `password`: every user starts with this one. Its first 8 characters are also the VNC password of the displays.
- `rustdesk_id`: empty, or left out, to do without RustDesk. Its password is not the SSH one.

**Whoever has this file can enter the server.** Git ignores it: do not add it to the repository, and do not send it
together with the program.

## Starting on Windows

Double-click **`VNC Tunnel Manager.exe`** (GitHub puts dots in place of the spaces: the name does not matter). To use
it on another PC, copy it there with the file of the server's data.

| Needed | If it is missing |
|---|---|
| Python, PyAV, pygame-ce | Not needed: they are inside the exe |
| plink (PuTTY) | Inside the exe; if the PC has a newer one, that one is used |
| RustDesk | Inside the exe, nothing to install. **Required programs…** also says whether you are signed in |
| TightVNC Viewer | Optional for standard VNC with the toolbar and both pointer options off and the default shortcut. The program offers to install it with winget: only the viewer, not the server. Windows asks for an administrator |

The first time, Windows may show "Windows protected your PC", because the exe has no digital signature:
"More info", then "Run anyway".

## Starting on Linux

The file is **`vnc-tunnel-manager`**, for 64-bit Intel and AMD PCs with Ubuntu 22.04, Linux Mint 21, Debian 12 or
later. It also starts on Fedora 43. There is nothing to install: plink, RustDesk and what shows the displays are
inside.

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

**Open screen** opens the display, and its tunnel too if it is closed. The **Compression** switch next to it
says how. It is on until you turn it off, and each display remembers its own.

- With **Compression** on, the server sends H.265 (HEVC) video. Mouse, keyboard and clipboard work as
  usual. The server needs FFmpeg with `hevc_nvenc` (NVIDIA), `hevc_vaapi` (Intel/AMD) or `libx265`
  (CPU). The program tries them in that order. The window's title says which one is in
  use, with frames per second and Mbit/s. **Ctrl+Alt+Enter** switches full screen on and off. If the server
  cannot do it, the program says why and offers to open the display without compression.
- **Off**: the built-in viewer on both platforms by default, with sharp text and little work for the server.

A virtual display lets only the user who started it capture its image. If the display belongs to another of
the program's users, compression captures it as that user, with that user's password, and the window's title
says so ("as anna"). The tunnel stays yours. If the display belongs to someone the program does not know,
it tells you who.

**Speed** changes the quality of both. A click on it, or on the switch, also applies to the screens already
open: they close and reopen in the same place.

| | Compression off | Compression on |
|---|---|---|
| Slow line | the original program's options | up to 8 Mbit/s, quality 23 |
| Normal line | less compression, better image | up to 15 Mbit/s, quality 21 |
| Fast line | least compression, best image | up to 30 Mbit/s, quality 19 |

## Who is viewing a display

**Viewing** lists the distinct SSH accounts with an established VNC connection to that display.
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
**Nobody** means the check returned no matching connections. **Unavailable** means it failed.

**Show remote cursor** shows the shared server pointer alongside your local pointer. On both
Windows and Linux, it reopens the screens in place using the built-in viewer. This works with
H.265 and with ordinary VNC when the server draws the cursor into the image. Turning it off
allows TightVNC for uncompressed screens on Windows when the toolbar is off and the shortcut is the default. The server still has one shared pointer
and you see its latest position regardless of which user moved it.

## Using several mice on the same display

Turn on **Independent pointers** for each user who needs a separate mouse and
keyboard. Other users can keep the setting off and use the shared VNC pointer.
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
updating so they start the new input helper. No server installation is needed.

Each interactive independent viewer has a paired X11 pointer and keyboard. Click a window before
typing. Moving over another window or scrolling leaves the keyboard on the window you
clicked. Mouse events, keyboard shortcuts and text use the same ordered SSH channel.
If the remote keyboard layout cannot type a character, the viewer shows a warning.

The clipboard is shared. Some window managers and applications use a single focus,
capture input exclusively or allow a single drag. Separate applications can work
better than two fields in one application in those cases.

The remote Linux display must support XInput 2 with multiple master pointers and XTEST.
It needs Python 3.8 or later and the X libraries (`python3 libx11-6 libxi6 libxtst6` on
Debian or Ubuntu). The SSH account needs access to that X11 display. As with compression,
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
- **Reconnect by itself if the line drops** is off for new users. Turn it on to restore the
  tunnels and screens after a connection loss. Existing preferences are preserved.
- Closing a tunnel, or the window, also closes its screens.

On the **first connection** from a PC the program shows the server's fingerprint and asks you to confirm
it. If you can, compare it with what this prints on the server:
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. If it ever changes, the program warns you before
sending the password.

## How it reaches the server

1. It tries the direct connection, and uses it if the server answers.
2. If RustDesk already has a tunnel open on local port 2222, opened by you, it uses that one.
3. Otherwise it starts its own RustDesk, hidden, opens a "TCP tunnel" to the server's ID and sends the
   same SSH connection through it. It finds the SSH port by itself: 22 first, then `ssh_port`.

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
  you choose, saved at once: user name, compression of each display, speed, checkboxes, names, place and size
  of the window, whether the log is shown, and the server's fingerprint. The exe cannot write inside itself, so
  this file is its memory: a new version of the exe finds it there. Delete it to start afresh: the program
  will ask for the file with the server's data again.
- `%LOCALAPPDATA%\VncTunnelManager`: RustDesk unpacked, about 80 MB, only if it was needed.
- `%APPDATA%\RustDesk`: RustDesk's settings, with the tunnels to the server. If you already use RustDesk,
  the rest of your settings stays as it is.
- A PuTTY session named `VncTunnelManager`: it checks the line every 30 seconds.

On Linux: `~/.config/VncTunnelManager` (settings), `~/.local/share/VncTunnelManager` (RustDesk unpacked, about
90 MB, and the PuTTY session) and `~/.config/rustdesk` (RustDesk's settings).

## Running the code

On Windows, `Start VNC Tunnel Manager.cmd` runs the code with Python 3.9 or later and, if there is none, offers to
install it for your user only. It needs the whole folder. Compression and both pointer options also require PyAV and pygame-ce.

```
py -m pip install av pygame-ce
```

On Linux, with Python 3.10 or later. The displays, with or without compression, need PyAV and pygame-ce:

```
sudo apt install python3-tk python3-venv
python3 -m venv ~/vtm
~/vtm/bin/pip install av pygame-ce
~/vtm/bin/python vnc_tunnel_manager.pyw
```

## Building the programs

For each new version, increase `VERSION` in `version.py` (three numbers, for example `2.1.4`).
Push the version change together with the runtime files to `main`. Build both executables from
that commit and publish a stable release tagged `v2.1.4` with `VNC.Tunnel.Manager.exe` and
`vnc-tunnel-manager`. The tag and embedded version must agree. Keep the `--check-install` startup
check compatible with older updaters.

On Windows, run these commands from PowerShell in the project folder. Use a Python
environment where the `python` command starts the interpreter with Tkinter.

```
python -m pip install pyinstaller av pygame-ce
.\windows\check.ps1
```

The script runs the Windows tests, builds `dist/VNC.Tunnel.Manager.exe` and checks that
the packaged HEVC decoder, plink and RustDesk load or are present. It uses test credentials
and a local SSH test server.

The Linux program, on Ubuntu 22.04. What is built there also runs on newer systems, not the other way round:

```
sudo apt install python3-venv python3-tk libpython3.10 binutils
sh linux/build.sh
```

It takes plink and RustDesk from `linux/tools`. `linux/build_plink.sh` makes that plink again from PuTTY's source.

## Tests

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
