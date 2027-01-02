"""Build the client-only receiver and its redistributable source archive."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


HERE = Path(__file__).resolve().parent
BUILD = HERE / "build"
DIST = HERE / "dist"
REPO = "https://github.com/moonlight-stream/moonlight-common-c.git"
REV = "44e770af3c04c440bca21856785bde3e936bf163"
WINDOWS = sys.platform == "win32"


def run(*command, cwd=HERE):
    subprocess.run(command, cwd=cwd, check=True)


def get_source():
    # The release source archive already contains the pinned tree.
    bundled = HERE / "moonlight-common-c"
    if bundled.is_dir():
        return bundled

    checkout = BUILD / REV
    if not (checkout / ".git").exists():
        run("git", "init", checkout)
    if subprocess.run(["git", "cat-file", "-e", REV], cwd=checkout,
                      stderr=subprocess.DEVNULL).returncode:
        run("git", "fetch", "--depth=1", "--no-tags", REPO, REV, cwd=checkout)
    run("git", "checkout", "--detach", REV, cwd=checkout)
    run("git", "submodule", "update", "--init", "--recursive", cwd=checkout)
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=checkout):
        raise SystemExit(f"Unexpected changes in {checkout}")
    return checkout


def adapt_source(source):
    # Keep the original tree and source archive pristine. Only the build copy changes.
    out = BUILD / "wolf"
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(source, out, ignore=shutil.ignore_patterns(".git"))
    src = out / "src"
    connection = src / "Connection.c"
    code = connection.read_text(encoding="utf-8")
    # Keep the stage counter transitions but omit input, including haptics
    # negotiation and Moonlight's automatic wake-up mouse movement.
    for name in ("initializeInputStream", "stopInputStream", "destroyInputStream"):
        code = code.replace(f"{name}();", "/* No GameStream input in VTM. */")
    start = code.index('    Limelog("Starting input stream...')
    end = code.index("    ListenerCallbacks.connectionStarted();", start)
    code = code[:start] + code[end:]
    if "InputStream(" in code or "LiSend" in code:
        raise SystemExit("Unexpected Moonlight input implementation")
    connection.write_text(code, encoding="utf-8")
    (src / "InputStream.c").unlink()

    # Wolf uses the RTSP Host header to distinguish sessions sharing a
    # source IP. Preserve its launch URL even with low-bandwidth stereo.
    rtsp = src / "RtspConnection.c"
    code = rtsp.read_text(encoding="utf-8")
    start = code.index("    if (StreamConfig.bitrate >= HIGH_AUDIO_BITRATE_THRESHOLD &&")
    end = code.index("        // If we have an RTSP URL", start)
    code = code[:start] + "    if (serverInfo->rtspSessionUrl != NULL) {\n" + code[end:]
    rtsp.write_text(code, encoding="utf-8")
    # Upstream's full-length polls in TCP connect and RTSP receive do not
    # observe LiInterruptConnection. Keep the same overall timeout but
    # recheck cancellation every 100 ms while waiting on a silent host.
    for file, timeout, indent in [(src / "PlatformSockets.c", "timeoutSec", "    "),
                                  (rtsp, "RTSP_RECEIVE_TIMEOUT_SEC", "        ")]:
        code = file.read_text(encoding="utf-8")
        wait = f"err = pollSockets(&pfd, 1, {timeout} * 1000);"
        if code.count(wait) != 1:
            raise SystemExit("Unexpected Moonlight connection wait")
        code = code.replace(wait, f"""err = 0;
{indent}for (int i = 0; i < {timeout} * 10 && !err && !ConnectionInterrupted; ++i) {{
{indent}    err = pollSockets(&pfd, 1, 100);
{indent}}}""")
        file.write_text(code, encoding="utf-8")
    return out


def package(source, vcpkg):
    shutil.copyfile(HERE / "NOTICE.txt", DIST / "NOTICE.txt")
    notices = [source / name for name in ("LICENSE.txt", "enet/LICENSE", "nanors/LICENSE")]
    notices.extend((source / "nanors/deps/obl").glob("LICENSE*"))
    if vcpkg:
        for lib in ("openssl", "expat"):
            notices.append(vcpkg / "installed/x64-windows-static/share" / lib / "copyright")
    with (DIST / "LICENSES.txt").open("w", encoding="utf-8") as file:
        for notice in notices:
            file.write(f"\n{notice.parent.name}/{notice.name}\n\n")
            file.write(notice.read_text(encoding="utf-8"))
            file.write("\n")

    with zipfile.ZipFile(BUILD / "vtm-moonlight-source.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("BUILD.md", "CMakeLists.txt", "NOTICE.txt", "build.py", "receiver.cpp", "test_receiver.py"):
            z.write(HERE / name, name)
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(source)
            if ".git" not in relative.parts and path.is_file():
                z.write(path, "moonlight-common-c/" + relative.as_posix())


def main():
    BUILD.mkdir(exist_ok=True)
    source = get_source()
    modified = adapt_source(source)
    binary = BUILD / "cmake"
    vcpkg = None
    options = []
    if WINDOWS:
        vcpkg = Path(os.environ["VCPKG_INSTALLATION_ROOT"])
        options = ["-G", "Visual Studio 17 2022", "-A", "x64",
                   f"-DCMAKE_TOOLCHAIN_FILE={vcpkg}/scripts/buildsystems/vcpkg.cmake",
                   "-DVCPKG_TARGET_TRIPLET=x64-windows-static"]
    run("cmake", "-S", HERE, "-B", binary, "-DCMAKE_BUILD_TYPE=Release",
        f"-DMOONLIGHT_SOURCE={modified}", *options)
    run("cmake", "--build", binary, "--config", "Release", "--parallel")
    run("cmake", "--install", binary, "--config", "Release", "--prefix", DIST)
    run(sys.executable, HERE / "test_receiver.py")
    package(source, vcpkg)


if __name__ == "__main__":
    main()
