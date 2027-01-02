# H.265 over UDP for a VNC display

The viewer uses the existing pinned SSH login to run a temporary video sender on the
Linux machine that owns the X11 display. Keyboard, mouse and clipboard stay on their
existing channels. This path needs no resident video service or privileged account.

## Set up the Linux host

The login must be able to read the display's Xauthority cookie and capture the screen.
Use the display owner's account or configure that account in the manager. On Debian
or Ubuntu the following packages provide the runtime and display discovery tools.

```sh
sudo apt install python3 python3-cryptography ffmpeg iproute2 procps
python3 -I -c 'from cryptography.hazmat.primitives.ciphers.aead import AESGCM'
ffmpeg -hide_banner -bsfs | grep hevc_metadata
ffmpeg -hide_banner -encoders | grep -E 'hevc_nvenc|hevc_vaapi|libx265'
```

The helper uses Python 3.8 or later. FFmpeg needs X11 capture, the
`hevc_metadata` filter and at least one usable H.265 encoder. It probes NVIDIA
NVENC, VAAPI and then libx265 in the same order as the SSH video mode.

## Choose the video path

Select the server once in **Tailscale…**. When the SSH route is Tailscale,
the manager sends video to the same verified device and binds the sender to that
device's Tailscale IPv4 address. Allow UDP 49020–49059 on the trusted VPN.
A successful session shows **VNC · Tailscale UDP**.

With **RustDesk backup**, an unreachable Tailscale SSH service switches to the
RustDesk tunnel. Video stays on SSH, including when **VNC · UDP** was selected.
The next Tailscale session can try UDP again. On a direct LAN without RustDesk
use **… → Video address for all displays…** to select a separate video address.

The receiver checks the first two IPv4 and IPv6 records in alternating order
within the startup budget. A silent address gets 1.5 seconds to answer the
authenticated probe. Once the network replies, the receiver waits for a complete
HEVC frame. If UDP fails, the viewer opens a new H.265 stream over SSH and
identifies the fallback below the selector. The next launch tries UDP again.
A working RustDesk TCP forward alone cannot guarantee UDP connectivity.

## Network and troubleshooting

For direct video, restrict **UDP 49020–49059** to trusted viewers on the server network. Each active stream binds one available port.
Tailscale requires no public video port forwarding. The viewer
sends the first packet, so it needs outbound UDP and return traffic. A tunnel
that only forwards TCP cannot carry these packets. Use the actual host's address
even when SSH travels through a relay.

If startup times out, check routing and both firewalls first. If capture is denied,
check the configured display owner and Xauthority. For video corruption or frequent
stalls, select a lower bandwidth profile. The manager waits for a complete decoded
frame before accepting the stream.

## Transport and packaging

The bundled `udp_sender.py` source and two fresh 256-bit keys are sent on the
SSH session's standard input. Each direction uses the cryptography library's
AES-GCM implementation with a separate key and an increasing 96-bit packet
counter. The sender requires an authenticated probe and a challenge returned from
the same UDP endpoint before starting capture. An SSH disconnect, six seconds
without authenticated client traffic during capture, or closing the viewer ends
the sender and its encoder process group.

Datagrams are capped at 1,200 bytes. The viewer briefly reorders packets and
requests missing packets from a 512-packet cache. The sender retransmits the
original ciphertext. After 75 ms or a full window the viewer drops the incomplete
frame and waits for a fresh keyframe. The encoder requests one every second.

Source builds need PyAV and `cryptography>=41` in the viewer environment.
Package `udp_video` and `udp_sender` as Python modules and also include
`udp_sender.py` as a data file next to the viewer modules. To test two live
streams on Linux, run `python -B tests/test_udp_video.py` from the source root.
The loopback test uses FFmpeg's generated test pattern and libx265. It skips if
the environment blocks UDP sockets.
