# VNC Tunnel Manager

Opens the SSH tunnels to the server and shows its displays `:101`–`:105`.

## Starting

Double-click **`VNC Tunnel Manager.exe`**. To use it on another PC, copy that one file.
The repository does not contain it: see "Running the code instead of the exe" to build it.

| Needed | If it is missing |
|---|---|
| Python, PyAV, pygame-ce | Not needed: they are inside the exe |
| plink (PuTTY) | Inside the exe; if the PC has a newer one, that one is used |
| RustDesk | Inside the exe, nothing to install. **Required programs…** also says whether you are signed in |
| TightVNC Viewer | Only used without compression. The program offers to install it with winget: only the viewer, not the server. Windows asks for an administrator |

The first time, Windows may show "Windows protected your PC", because the exe has no digital signature:
"More info", then "Run anyway".

## User name

The first time you connect, the program asks which user name to use on the server: `anna`, `bob` or
another one that you type. It remembers the answer. To change it, use the list at the top of the window,
which can also add names, remove the added ones and set a user's password. Changing user reconnects the
open tunnels.

Every user starts with the password written in the program. If the server refuses it, the program asks for
the right one and keeps it encrypted: only your Windows account on this PC can read it.

## Opening a display

**Open screen** opens the display, and its tunnel too if it is closed. The **Compression** switch next to it
says how. It is on until you turn it off, and each display remembers its own.

- **On**: the server's graphics card compresses the display as H.264, smoother on moving images. Mouse,
  keyboard and clipboard work as usual. The server needs `ffmpeg` (`sudo apt install ffmpeg`); without a
  usable NVIDIA, AMD or Intel card, its processor does the work. The window's title says which one is in
  use, with frames per second and Mbit/s. **Ctrl+Alt+Enter** switches full screen on and off. If the server
  cannot do it, the program says why and offers to open the display without compression.
- **Off**: TightVNC, with sharp text and little work for the server.

A virtual display lets only the user who started it capture its image. If the display belongs to another of
the program's users, compression captures it as that user, with that user's password, and the window's title
says so ("as anna"). The tunnel stays yours. If the display belongs to someone the program does not know,
it tells you who.

**Speed** changes the quality of both. A click on it, or on the switch, also applies to the screens already
open: they close and reopen in the same place.

| | Compression off (TightVNC) | Compression on |
|---|---|---|
| Slow line | the original program's options | up to 8 Mbit/s, quality 23 |
| Normal line | less compression, better image | up to 15 Mbit/s, quality 21 |
| Fast line | least compression, best image | up to 30 Mbit/s, quality 19 |

## Other controls

- **Open tunnel** opens only the tunnel.
- **⋯** names the display, restarts the tunnel and copies the local address.
- **View only** sends neither mouse nor keyboard. **Full screen** opens the screens full screen.
- **Fit to monitor** shrinks displays larger than your monitor. Without it, TightVNC keeps them at
  full size with scroll bars.
- **Show log** holds plink's messages, useful when something goes wrong.
- If the line drops, the program reconnects and reopens the screens that were open. The checkbox
  "Reconnect by itself if the line drops" turns this off.
- Closing a tunnel, or the window, also closes its screens.

On the **first connection** from a PC the program shows the server's fingerprint and asks you to confirm
it. If you can, compare it with what this prints on the server:
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. If it ever changes, the program warns you before
sending the password.

## How it reaches the server

1. It tries the direct connection, and uses it if the server answers.
2. If RustDesk already has a tunnel open on local port 2222, opened by you, it uses that one.
3. Otherwise it starts its own RustDesk, hidden, opens a "TCP tunnel" to the server's ID and sends the
   same SSH connection through it. It finds the SSH port by itself: 22 first, then 22022.

One RustDesk serves all the displays and closes with the last tunnel. Used this way, it does **not** let
anyone control this PC. If it has to ask you something, its window appears by itself; **Show RustDesk**
brings it up at any time.

**Signing in to RustDesk.** RustDesk's public servers only let you connect after a free sign-in, once per
PC. The program says so and opens RustDesk, which speaks the language of your Windows: click the blue Login
button in the middle of its window, then Continue with Google, GitHub or Microsoft, and finish in the
browser. The program then reconnects by itself.

**On the server**, once:

- RustDesk running, better if installed as a service so that it starts with the computer;
- a permanent password (the one-time password changes after each session);
- "Enable TCP tunneling" in the security settings: normally already on;
- no mandatory click to accept, and no two-factor authentication.

## Connection parameters

They are at the top of `vnc_tunnel_manager.pyw`, the same as in the original program, plus the suggested
user names (`SSH_USERS`) and RustDesk's ID (`RUSTDESK_ID`, empty to do without RustDesk).

The two passwords are in `server_passwords.py`, which git ignores, so **a fresh copy of the repository does
not have it**. Copy `server_passwords.example.py` to that name and write them in. RustDesk's password is not
the SSH one. After changing any of these, build the exe again.

**The passwords can be read both from that file and from the exe**: whoever gets them can enter the server.
So git ignores the exe too. Do not add either to the repository.
While RustDesk is in use, other programs of the same user can read its password too: RustDesk only accepts
it on its command line.

## What it writes on the PC

- `%APPDATA%\VncTunnelManager\settings.json`: everything you choose, saved at once: user name, compression of
  each display, speed, checkboxes, names, place and size of the window, whether the log is shown, and the
  server's fingerprint. The exe cannot write inside itself, so this file is its memory: a new version of
  the exe finds it there. Delete it to start afresh.
- `%LOCALAPPDATA%\VncTunnelManager`: RustDesk unpacked, about 80 MB, only if it was needed.
- `%APPDATA%\RustDesk`: RustDesk's settings, with the tunnels to the server. If you already use RustDesk,
  the rest of your settings stays as it is.
- A PuTTY session named `VncTunnelManager`: it checks the line every 30 seconds.

## Running the code instead of the exe

`Start VNC Tunnel Manager.cmd` runs the code with Python 3.9 or later and, if there is none, offers to
install it for your user only. It needs the whole folder. Compression also needs:

```
py -m pip install av pygame-ce
```

To build the exe again, from this folder:

```
py -m pip install pyinstaller av pygame-ce
py -m PyInstaller --onefile --windowed --noupx --noconfirm --name "VNC Tunnel Manager" --icon tools/icon.ico --add-data "tools;tools" --hidden-import video_window --distpath . vnc_tunnel_manager.pyw
```

The `build` folder and the `.spec` file left behind can be deleted.

## Tests

```
python -m unittest discover -s tests
```

They use the real plink, TightVNC and RustDesk against pretend servers on `127.0.0.1`, and never contact
your server. Close RustDesk before running them. The compression tests are skipped without PyAV
and pygame-ce.

## Licences

PuTTY is under the MIT licence. RustDesk 1.5.5 is included unmodified under the AGPL v3. PyAV (with FFmpeg)
and pygame-ce (with SDL) are included unmodified under the BSD, GPL/LGPL and LGPL licences. Texts, origin
and source code: `RUSTDESK-NOTICE.txt` and `VIDEO-NOTICE.txt` in `tools`.
