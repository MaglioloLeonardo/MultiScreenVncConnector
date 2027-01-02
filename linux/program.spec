# Recipe of PyInstaller for the Linux file. build.sh runs it, from the folder of the sources.
import os

# Libraries every desktop has, left out so that the system's own are used. They must not be older
# than what the graphics drivers of the system ask for: with our libstdc++ Mesa does not load and
# the window of the displays falls back to drawing with the processor.
# libexpat is not in the list on purpose: Ubuntu's libpython asks for a function Debian 12's has not.
SYSTEM = {"libmvec.so.1", "libstdc++.so.6", "libgcc_s.so.1", "libz.so.1", "libfontconfig.so.1",
          "libfreetype.so.6", "libpng16.so.16", "libbrotlidec.so.1", "libbrotlicommon.so.1", "libuuid.so.1",
          "libX11.so.6", "libXext.so.6", "libXrender.so.1", "libXau.so.6", "libXdmcp.so.6",
          "libbsd.so.0", "libmd.so.0"}

a = Analysis(["../vnc_tunnel_manager.pyw"], pathex=[os.getcwd()],
             binaries=[("../connector/dist/vtm-network", "connector/dist"), ("../native/dist/vtm-moonlight", "native/dist")],
             datas=[("../connector/dist/LICENSES.txt", "connector/dist"), ("tools", "linux/tools"), ("../tools/*.txt", "tools"),
              ("../mpx_server.py", "."), ("../wolf_x11.py", "."), ("../udp_sender.py", "."),
              ("../native/dist/*.txt", "native/dist"), ("../native/build/vtm-moonlight-source.zip", "native")],
             hiddenimports=["av", "pygame", "cryptography.hazmat.primitives.ciphers.aead"], excludes=["numpy", "PIL", "system_windows"])
a.binaries = [entry for entry in a.binaries if entry[0] not in SYSTEM]
exe = EXE(PYZ(a.pure), a.scripts, a.binaries, a.datas, name="vnc-tunnel-manager", console=False)
