#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
for py in python3 python; do
    if command -v "$py" >/dev/null 2>&1 &&
       "$py" -B -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        exec "$py" -X utf8 -B "$root/scripts/installer.py" "$@"
    fi
done
printf '%s\n' 'Techne requires Python 3.9 or later (python3 or python).' >&2
exit 1
