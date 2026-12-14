#!/bin/sh
set -eu

root=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd -P)
venv="$root/.venv"
python="$venv/bin/python"

if [ ! -d "$venv" ]; then
    if ! command -v python3 >/dev/null 2>&1; then
        echo "ffmatch: install Python 3.10 or newer with venv support" >&2
        exit 1
    fi
    python3 -I -m venv "$venv"
fi

if [ ! -f "$venv/pyvenv.cfg" ] || [ ! -x "$python" ]; then
    echo "ffmatch: incomplete virtual environment at $venv. Repair it or move it aside and retry." >&2
    exit 1
fi

# Import this checkout without changing where relative media paths resolve.
exec "$python" -I -c '
import sys
if sys.version_info < (3, 10):
    sys.exit("ffmatch: Python 3.10 or newer is required")
sys.path.insert(0, sys.argv.pop(1))
from ffmatch.cli import main
raise SystemExit(main())
' "$root" "$@"
