"""Build the embedded Tailscale service for the current OS and collect notices."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"


def go(*args):
    return subprocess.check_output(["go", *args], cwd=ROOT, text=True,
                                   env=dict(os.environ, CGO_ENABLED="0", GOTOOLCHAIN="go1.27.4")).strip()


def build():
    DIST.mkdir(exist_ok=True)
    program = DIST / ("vtm-network.exe" if sys.platform == "win32" else "vtm-network")
    go("mod", "download")
    print(go("mod", "verify"))
    go("build", "-mod=readonly", "-trimpath", "-ldflags=-s -w", "-o", str(program), ".")
    subprocess.run([program, "--check"], check=True, timeout=15)
    modules = go("list", "-mod=readonly", "-deps", "-f",
                 "{{if .Module}}{{if not .Module.Main}}{{.Module.Path}} {{.Module.Version}} {{.Module.Dir}}{{end}}{{end}}",
                 ".")
    with (DIST / "LICENSES.txt").open("w", encoding="utf-8") as out:
        print("VTM network service\n", go("version"), file=out)
        print((Path(go("env", "GOROOT")) / "LICENSE").read_text(encoding="utf-8"), file=out)
        for record in sorted(set(modules.splitlines())):
            if not record.strip():
                continue
            name, version, directory = record.split(" ", 2)
            print("\n" + name, version, file=out)
            for path in sorted(Path(directory).iterdir()):
                if path.is_file() and path.name.upper().startswith(("LICENSE", "COPYING", "NOTICE", "COPYRIGHT")):
                    print(path.read_text(encoding="utf-8", errors="replace"), file=out)


if __name__ == "__main__":
    build()
