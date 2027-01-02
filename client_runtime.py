"""Choose the media path and prepare optional libraries for source checkouts."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

if sys.platform == "win32":
    import system_windows as system
else:
    import system_linux as system

ROUTES = {"auto": ("wolf", "udp", "legacy"), "wolf": ("wolf",),
          "udp": ("udp", "legacy"), "legacy": ("legacy",)}
LABELS = {"wolf-ts": "Wolf · Tailscale UDP", "udp-ts": "VNC · Tailscale UDP",
          "wolf-rd": "Wolf · RustDesk", "wolf-ssh": "Wolf · SSH",
          "wolf": "Wolf · UDP", "udp": "VNC · UDP", "legacy": "VNC · SSH", "raw": "VNC · Raw",
          "udp-fallback": "VNC · SSH (UDP unavailable)", "prepare": "Preparing…", "try-wolf": "Trying Wolf…", "try-udp": "Trying UDP…",
          "try-legacy": "Opening SSH…", "try-raw": "Opening VNC…"}
FROZEN = bool(getattr(sys, "frozen", False))


def routes(mode, compressed, rustdesk=False):
    if not compressed:
        return ("raw",)
    if rustdesk and mode == "udp":
        return ("legacy",)
    if rustdesk and (mode == "auto" or mode not in ROUTES):
        return ("wolf", "legacy")
    return ROUTES.get(mode, ROUTES["auto"])


def route_label(backend, rustdesk=False, relayed=False, tailscale=False):
    if backend == "wolf" and (rustdesk or relayed):
        backend = "wolf-rd" if rustdesk else "wolf-ssh"
    elif tailscale and backend in ("wolf", "udp"):
        backend += "-ts"
    return LABELS.get(backend, "VNC")


def report(options, stage):
    """Only route codes cross this boundary, never host data, errors or keys."""
    if not options.get("media_id") or stage not in LABELS:
        return
    path = status_path(Path(options["settings"]), options["disp"])
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="ascii") as f:
            f.write(options["media_id"] + " " + stage)
        os.replace(f.name, path)
    except OSError:
        pass


def status_path(settings, disp):
    return settings.parent / f"stream-{int(disp)}.status"


def status(settings, disp, identity):
    try:
        with status_path(settings, disp).open("r", encoding="ascii") as f:
            key, _, stage = f.read(128).partition(" ")
        return LABELS.get(stage, "") if key == identity else ""
    except (OSError, ValueError):
        return ""


def prepare(udp=False):
    """Frozen releases are fully offline. Source users get private wheel caches."""
    if FROZEN:
        return
    if sys.platform == "linux" and Path(sys.executable).resolve().parent == Path("/usr/bin"):
        # Debian venv installations often already have the system cryptography package.
        distro = "/usr/lib/python3/dist-packages"
        if udp and not importlib.util.find_spec("cryptography") and distro not in sys.path:
            sys.path.append(distro)
    targets = {"cryptography": "cryptography>=42"} if udp else {"av": "av>=14", "pygame": "pygame-ce>=2.5.6"}
    root = system.DATA_DIR / "runtime" / sys.implementation.cache_tag
    for name, spec in targets.items():
        folder = root / name
        if folder.is_dir() and str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
        if importlib.util.find_spec(name) is not None:
            continue
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(dir=root) as work:
                dest = Path(work) / "wheels"
                subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                                "install", "--no-input", "--only-binary=:all:", "--target", str(dest), spec],
                               timeout=75, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=True, **system.POPEN)
                try:
                    dest.rename(folder)
                except OSError:
                    if not folder.is_dir():
                        raise
            sys.path.insert(0, str(folder))
            importlib.invalidate_caches()
            if importlib.util.find_spec(name) is None:
                raise OSError()
        except (OSError, subprocess.SubprocessError):
            raise OSError(f"Cannot prepare {name}. Download the portable client to use its bundled libraries.") from None
