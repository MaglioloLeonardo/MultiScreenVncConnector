"""Exercise the actual socket and credentials on the throwaway Linux Wolf runner."""
from argparse import Namespace
import json
import os
from pathlib import Path
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import enrollment as service


def main():
    owner = os.environ.get("SUDO_USER")
    if (os.getuid() != 0 or os.environ.get("GITHUB_ACTIONS") != "true" or owner != "runner"
            or service.ROOT.exists() or not (service.WOLF / "vtmguest").is_dir()
            or service.address() != "100.100.70.17"):
        raise SystemExit("Requires the disposable two-user Wolf fixture.")
    service.ROOT.mkdir(mode=0o711)
    # No account, OAuth API request or registration key. Only the local
    # access check runs outside the installer process.
    service.write(service.ROOT / "oauth.json", json.dumps({
        "id": "test", "secret": "tskey-client-" + "fixture",
    }).encode("ascii"), 0o600)
    with mock.patch("builtins.input", return_value="ALLOW"), mock.patch.object(service, "access_token"):
        service.install(Namespace(user=[owner, "vtmguest"], reuse=True))
    if service.local(service.PROBE) != b"VTM:error denied\n":
        raise RuntimeError("The broker accepted an unlisted UID.")
    print("Verified service activation, both authorized users and rejection of an unlisted UID")


if __name__ == "__main__":
    main()
