# VTM Moonlight receiver

Build the helper on the client platform with Python 3.10+, CMake 3.21+ and Git.
Use a 64-bit build environment. The script runs the local self-test and writes
the executable and notices to `dist/` under this directory. The corresponding
source is written to `build/vtm-moonlight-source.zip`. Include the archive with
binary releases. It contains the original Moonlight checkout and recursive
dependencies. Extract it and run the same build command to build offline once
the toolchain, OpenSSL and Expat are installed.

## Linux x64

Run from the directory containing this file.

```sh
sudo apt-get update
sudo apt-get install -y build-essential cmake git python3 libssl-dev libexpat1-dev
python3 build.py
dist/vtm-moonlight --check
```

Ubuntu 22.04 supplies OpenSSL 3 and Expat as system libraries.

## Windows x64

Use Visual Studio 2022 with the C++ desktop workload and vcpkg. Set
`VCPKG_INSTALLATION_ROOT` to the vcpkg checkout. From this directory run

```powershell
& "$env:VCPKG_INSTALLATION_ROOT\vcpkg.exe" install openssl:x64-windows-static expat:x64-windows-static
python build.py
.\dist\vtm-moonlight.exe --check
```

The build links the Microsoft runtime, OpenSSL, Expat and Moonlight statically.

## Protocol

Launch one child per stream with binary stdin and stdout pipes. The parent
does the pinned HTTPS exchange with Wolf, including launch or resume, and
cancels the session afterwards. Send exactly twelve ASCII fields in this
order, each terminated by a single LF. No spaces, CR, or NUL are accepted.
Each field is limited to 255 bytes.

| Line | Content |
| --- | --- |
| 1 | Literal `VTM1` |
| 2 | Actual Wolf host name or IP, without a port |
| 3 | Server appversion, such as 7.1.431.-1 |
| 4 | GfeVersion, or an empty line if absent |
| 5 | Original sessionUrl0, or empty for the default RTSP port |
| 6 | Decimal ServerCodecModeSupport mask with HEVC bit 256 set |
| 7–8 | Even width and height in pixels, one per line |
| 9 | Frame rate in frames per second |
| 10 | Video bitrate in kilobits per second |
| 11 | The launch rikey, exactly 32 hexadecimal digits |
| 12 | The launch rikeyid as a signed or unsigned 32-bit decimal integer |

Use the same mode as the launch request, with corever=1 and
surroundAudioInfo=196610. Wolf may return a synthetic IPv4 address to
distinguish sessions on a shared network. The helper connects to the host
on line 2 and preserves line 5 for RTSP negotiation.

Flush stdin and keep it open. Send ASCII I to request an IDR after a decoder
error. Send Q or close stdin to stop. Read each frame as a four-byte unsigned
big-endian length and that many bytes of HEVC Main Annex B data. The maximum
length is 32 MiB. A partial frame at EOF must be discarded. The helper uses
Moonlight's pull renderer with its bounded queue. No audio is played or
forwarded. GameStream still negotiates its audio channel.

Exit code 0 indicates a clean stop. Code 2 indicates invalid setup or input,
3 a failed connection, and 4 an interrupted stream. Library logging is
disabled. Keep launch data out of command lines, environment and logs.

## Build inputs and tests

The pinned Moonlight revision is listed in NOTICE.txt. On a clean checkout
the script fetches that commit over HTTPS and initializes the submodules at
the revisions recorded by Git. It edits only a private build copy. The edits
remove the input thread, preserve Wolf's RTSP session address and check for
cancellation during TCP and RTSP waits. The source archive includes the
unmodified upstream tree, the script that makes the edits and the tests.
For repeat builds use the same OS, compiler and OpenSSL and Expat packages.
Keep the installed notices alongside redistributed executables.

The build runs test_receiver.py. It checks the linked library and frame
packing, rejection of malformed inputs, RTSP session selection and clean
shutdown during an unanswered request on a loopback socket. It does not
require a Wolf instance. The --check command alone is silent and offline.
