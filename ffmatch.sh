#!/bin/sh
set -eu

root=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd -P)
venv="$root/.venv"

has_python() {
    command -v "$1" >/dev/null 2>&1 &&
        "$@" -I -c 'import sys, venv; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1
}

create_venv() {
    # Prefer the Windows launcher in Git Bash. A python3 alias can point to
    # the Microsoft Store even when a working Python is already installed.
    case "${MSYSTEM:-}" in
        MINGW*|MSYS*|UCRT*|CLANG*) windows=yes ;;
        *) windows=no ;;
    esac
    if [ "$windows" = yes ] && has_python py -3; then
        py -3 -I -m venv "$venv"
    elif [ "$windows" = yes ] && has_python python; then
        python -I -m venv "$venv"
    elif has_python python3; then
        python3 -I -m venv "$venv"
    elif [ "$windows" = no ] && has_python python; then
        python -I -m venv "$venv"
    else
        echo "ffmatch: install Python 3.10 or newer with venv support" >&2
        exit 1
    fi
}

if [ ! -d "$venv" ]; then
    create_venv
fi

python="$venv/bin/python"
if [ ! -x "$python" ]; then
    python="$venv/Scripts/python.exe"
fi
if [ ! -f "$venv/pyvenv.cfg" ] || [ ! -x "$python" ]; then
    echo "ffmatch: incomplete virtual environment at $venv. Repair it or move it aside and retry." >&2
    exit 1
fi

exec "$python" -I "$root/ffmatch/__main__.py" "$@"
