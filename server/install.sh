#!/bin/sh
# Use the distribution Python and ignore environment/site-path overrides as root.
set -eu
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
exec /usr/bin/python3 -I "$(dirname "$0")/provision.py" "$@"
