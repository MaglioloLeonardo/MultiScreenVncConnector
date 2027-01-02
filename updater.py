"""Public GitHub updates. Download and validate before touching an installation."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from version import VERSION

REPOSITORY = "MaglioloLeonardo/MultiScreenVncConnector"
API = "https://api.github.com/repos/" + REPOSITORY
WEB = "https://github.com/" + REPOSITORY
ENTRY = "vnc_tunnel_manager.pyw"
MAX_BYTES = 300 * 1024 * 1024
FROZEN = bool(getattr(sys, "frozen", False))


class UpdateError(Exception):
    """Messages safe to show in the window and log, without signed download URLs."""


class GithubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        if dest.scheme != "https" or not (dest.hostname in ("api.github.com", "github.com", "codeload.github.com")
                                           or (dest.hostname or "").endswith(".githubusercontent.com")):
            raise UpdateError("GitHub redirected the download to an unexpected site.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(path, accept="application/vnd.github+json"):
    """Read from the fixed public repository without any GitHub credentials."""
    # Use public downloads for large files. Only metadata needs the rate-limited API.
    root = WEB if path.startswith(("/releases/download/", "/archive/")) else API
    req = Request(root + path, headers={"Accept": accept, "User-Agent": "VncTunnelManager/" + VERSION})
    try:
        return build_opener(GithubRedirect()).open(req, timeout=20)
    except HTTPError as exc:
        with exc:
            if exc.code in (403, 429):
                raise UpdateError(f"GitHub limited update requests (HTTP {exc.code}). Try again later.") from None
            if exc.code in (401, 404):
                raise UpdateError("The public repository or requested version is unavailable on GitHub.") from None
            raise UpdateError(f"GitHub returned HTTP {exc.code}.") from None
    except TimeoutError:
        raise UpdateError("GitHub took too long to respond. Check your connection and try again.") from None
    except (OSError, HTTPException):
        raise UpdateError("Could not reach GitHub. Check the network and try again.") from None


def metadata(path):
    with request(path) as stream:
        return json.loads(stream.read(4 * 1024 * 1024))


def version_number(tag):
    match = re.fullmatch(r"v?([0-9]{1,6})\.([0-9]{1,6})(?:\.([0-9]{1,6}))?", tag)
    if not match:
        raise UpdateError("Expected a stable version such as v1.2.3.")
    return tuple(map(int, match.groups("0")))


def source_version(data):
    match = re.fullmatch(rb"""\s*VERSION\s*=\s*["']([0-9.]+)["']\s*""", data)
    if not match:
        raise UpdateError("Invalid version.py on GitHub.")
    return match[1].decode("ascii")


@dataclass(frozen=True)
class Update:
    version: str
    path: str
    digest: str = ""              # release assets only
    size: int = 0


def latest(*, frozen=FROZEN) -> Update | None:
    if not frozen:
        # Pin both reads to one commit even if main changes while the question is open.
        sha = metadata("/git/ref/heads/main")["object"]["sha"]
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise UpdateError("Invalid GitHub commit.")
        with request("/contents/version.py?ref=" + sha, "application/vnd.github.raw+json") as stream:
            version = source_version(stream.read(1024))
        if version_number(version) > version_number(VERSION):
            return Update(version, f"/archive/{sha}.zip")
        return None

    release = metadata("/releases/latest")
    if release.get("draft") or release.get("prerelease"):
        return None
    number = version_number(release["tag_name"])
    if number <= version_number(VERSION):
        return None
    version = ".".join(map(str, number))
    name = "VNC.Tunnel.Manager.exe" if sys.platform == "win32" else "vnc-tunnel-manager"
    for asset in release["assets"]:
        if asset["name"] == name and asset["state"] == "uploaded":
            digest = asset.get("digest") or ""
            if not re.fullmatch("sha256:[0-9a-f]{64}", digest) or not 0 < asset["size"] <= MAX_BYTES:
                raise UpdateError("GitHub did not provide a valid size and SHA-256 for the program.")
            return Update(version, f"/releases/download/{release['tag_name']}/{name}", digest[7:], asset["size"])
    raise UpdateError(f"Release {version} has no {name}.")


def _silent(stage, received=0, total=0):
    pass


def download(update, target, progress=_silent):
    digest = hashlib.sha256()
    with request(update.path, "application/octet-stream") as stream, target.open("xb") as out:
        length = getattr(stream, "headers", {}).get("Content-Length", "")
        total = update.size or (int(length) if length.isdigit() else 0)
        if total > MAX_BYTES:
            raise UpdateError("The download is too large.")
        progress("Downloading", 0, total)
        # Deliver progress even when the connection is too slow to fill a buffer.
        read = getattr(stream, "read1", stream.read)
        while True:
            try:
                chunk = read(64 * 1024)
            except (OSError, HTTPException):
                raise UpdateError("The download was interrupted. Check your connection and retry.") from None
            if not chunk:
                break
            if out.tell() + len(chunk) > (total or MAX_BYTES):
                raise UpdateError("The download is larger than expected.")
            out.write(chunk)
            digest.update(chunk)
            progress("Downloading", out.tell(), total)
        if not out.tell() or (total and out.tell() != total):
            raise UpdateError("The download stopped before it was complete. Please retry.")
        if update.digest and digest.hexdigest() != update.digest:
            raise UpdateError("The downloaded program did not match the GitHub release.")


# Only runtime files are managed. Keep connection.json, settings, the interpreter,
# the launcher icon and other local files in place. Never use extractall on an update.
REQUIRED = {ENTRY, "drawing.py", "rfb_images.py", "video_window.py", "system_linux.py",
            "system_windows.py", "version.py", "updater.py", "presence.py", "tailnet.py", "vtm_network.py", "pointer_session.py", "mpx_server.py",
            "cursor_overlay.py", "viewer_controls.py", "client_runtime.py", "wolf_stream.py",
            "wolf_control.py", "wolf_session.py", "wolf_x11.py", "udp_sender.py", "udp_video.py"}
TOOL = re.compile(r"(?:linux/tools/(?:plink|rustdesk-[0-9.]+-x86_64\.deb)|"
                  r"tools/(?:plink\.exe|rustdesk-[0-9.]+\.zip|icon\.ico|[A-Za-z0-9.-]+\.txt))")


def extract_sources(archive, folder, version):
    files = set()
    with zipfile.ZipFile(archive) as source:
        size = 0
        prefix = None
        for item in source.infolist():
            root, _, name = item.filename.partition("/")
            # New versions can add runtime modules alongside the existing ones.
            module = re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*\.py", name) and name.casefold() != "server_passwords.py"
            if item.is_dir() or not (module or name == ENTRY or TOOL.fullmatch(name)):
                continue
            prefix = prefix or root
            size += item.file_size
            if (not root or root in (".", "..") or root != prefix or name in files or size > MAX_BYTES
                    or stat.S_ISLNK(item.external_attr >> 16)):
                raise UpdateError("Invalid source archive.")
            files.add(name)
            dest = folder / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with source.open(item) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
            if module or name == ENTRY:
                compile(dest.read_bytes(), name, "exec")
            elif name == "linux/tools/plink":
                dest.chmod(0o755)
    if not REQUIRED <= files or source_version((folder / "version.py").read_bytes()) != version:
        raise UpdateError("The downloaded sources are incomplete or have a different version.")
    return sorted(files)


@dataclass
class Installation:
    root: Path
    work: Path
    files: list[str]
    frozen: bool

    def discard(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def replace(self):
        """Swap only validated files. On failure roll back all earlier replacements."""
        changed = []
        try:
            for name in self.files:
                dest, backup = self.root / name, self.work / "old" / name
                if dest.resolve() != dest:
                    raise UpdateError(f"Refusing to overwrite a symbolic link at {name}.")
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dest, backup)
                os.replace(self.work / "new" / name, dest)
                changed.append((dest, backup))
        except Exception:
            for dest, backup in reversed(changed):
                if backup.exists():
                    os.replace(backup, dest)
                else:
                    dest.unlink()
            raise

    def restart(self):
        if self.frozen and sys.platform == "win32":
            # PyInstaller's Windows bootloader holds the exe open until after Python exits.
            # Pass paths in the environment so they are never interpreted as shell syntax.
            script = """
$ErrorActionPreference = 'Stop'
for ($i=0; $i -lt 120; $i++) {
    try {
        [IO.File]::Replace($env:VTM_NEW, $env:VTM_DEST, (Join-Path $env:VTM_TEMP 'previous.exe'))
        break
    } catch { Start-Sleep -Milliseconds 250 }
}
if (Test-Path -LiteralPath $env:VTM_NEW) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show('Update failed. The previous version is still installed.')
}
Remove-Item -LiteralPath $env:VTM_TEMP -Recurse -Force -ErrorAction SilentlyContinue
Start-Process -FilePath $env:VTM_DEST
"""
            name, = self.files
            env = dict(os.environ, VTM_NEW=str(self.work / "new" / name), VTM_DEST=str(self.root / name),
                       VTM_TEMP=str(self.work), PYINSTALLER_RESET_ENVIRONMENT="1")
            powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            subprocess.Popen([powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                             env=env, creationflags=subprocess.CREATE_NO_WINDOW)
            return
        self.replace()
        self.discard()
        args = [sys.executable]
        if self.frozen:
            os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        else:
            args.append(str(self.root / ENTRY))
        if sys.platform == "win32":
            # Use subprocess quoting for pythonw.exe and script paths containing spaces.
            subprocess.Popen(args, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            os.execv(sys.executable, args)


def prepare(update, target=None, *, progress=_silent) -> Installation:
    """Stage next to the destination on the same filesystem for atomic replacements."""
    if target is None:
        target = Path(sys.executable) if FROZEN else Path(__file__).with_name(ENTRY)
    target = target.resolve()
    root = target.parent
    work = Path(tempfile.mkdtemp(prefix=".vtm-update-", dir=root))
    try:
        folder = work / "new"
        folder.mkdir()
        if update.digest:
            download(update, folder / target.name, progress)
            (folder / target.name).chmod(0o755)
            files = [target.name]
        else:
            archive = work / "sources.zip"
            download(update, archive, progress)
            progress("Unpacking the update…")
            files = extract_sources(archive, folder, update.version)
        command = [str(folder / target.name)] if update.digest else [sys.executable, "-B", str(folder / ENTRY)]
        progress("Testing the new version…")
        probe = subprocess.run([*command, "--check-install", update.version], cwd=folder, timeout=60,
                               env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if probe.returncode:
            raise UpdateError("The new version could not start on this computer.")
        return Installation(root, work, files, bool(update.digest))
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


class UpdateJob:
    """One cancellable check or download. The worker never touches the GUI."""
    def __init__(self, update=None):
        self.update = update
        self.result = None
        self.error = ""
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._cancelled = False
        self.started = time.monotonic()
        self.report("Connecting to GitHub…" if update else "Checking GitHub for updates…", timeout=45)

    def report(self, stage, received=0, total=0, *, timeout=None):
        if self._cancelled:
            raise UpdateError("Update cancelled.")
        if timeout is None:
            timeout = 30 if stage == "Downloading" else 75
        self.status = stage, received, total, time.monotonic() + timeout

    def timed_out(self):
        now = time.monotonic()
        return now >= self.status[3] or now - self.started >= 15 * 60

    def cancel(self):
        # A late result from a cancelled request must never replace a newer one.
        with self._lock:
            self._cancelled = True
            if isinstance(self.result, Installation):
                self.result.discard()
                self.result = None

    def run(self):
        result = None
        try:
            result = prepare(self.update, progress=self.report) if self.update else latest()
        except UpdateError as exc:
            self.error = str(exc)
        except PermissionError:
            self.error = "Cannot write to the program folder. Move the program to a writable folder and retry."
        except subprocess.TimeoutExpired:
            self.error = "The new version did not start in time. The current version is unchanged."
        except (HTTPException, TimeoutError):
            self.error = "The connection to GitHub was interrupted. Please retry."
        except zipfile.BadZipFile:
            self.error = "The downloaded archive is incomplete or damaged. Please retry."
        except Exception as exc:
            # Avoid disclosing signed download URLs in the log.
            self.error = f"Could not {'prepare' if self.update else 'check for'} the update ({type(exc).__name__})."
        with self._lock:
            if self._cancelled and isinstance(result, Installation):
                result.discard()
            else:
                self.result = result
            self.done.set()
