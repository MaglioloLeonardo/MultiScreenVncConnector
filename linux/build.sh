#!/bin/sh
# Makes the Linux program, a single file. To be run on Ubuntu 22.04, the oldest system it has to work
# on: what is built there runs on newer ones, not the other way round.
#
#     sudo apt install python3-venv python3-tk libpython3.10 binutils git cmake build-essential libssl-dev libexpat1-dev
#     sh linux/build.sh [OUTPUT]
#
# The programs in linux/tools go inside: plink (see build_plink.sh) and the official package of
# RustDesk.
set -eu
sources=$(dirname "$(dirname "$(realpath "$0")")")
output=$(realpath "${1:-$sources/vnc-tunnel-manager}")
work=${WORK:-$HOME/vtm-build}
mkdir -p "$work"

# The last versions with a ready made package for Python 3.10.
if [ ! -x "$work/venv/bin/pyinstaller" ] || ! "$work/venv/bin/python" -c "import cryptography" 2>/dev/null; then
    python3 -m venv "$work/venv"
    "$work/venv/bin/pip" install --quiet --disable-pip-version-check --only-binary :all: \
        cryptography==46.0.5 av==17.1.0 pygame-ce==2.5.8 pyinstaller==6.22.3 pyinstaller-hooks-contrib==2026.11
fi

cd "$sources"
python3 native/build.py
python3 connector/build.py
"$work/venv/bin/pyinstaller" --noconfirm --clean \
    --log-level WARN --workpath "$work/build" --distpath "$work/dist" linux/program.spec
install -m 755 "$work/dist/vnc-tunnel-manager" "$output"
ls -l "$output"
