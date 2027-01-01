#!/usr/bin/env sh
# Katlans CLI wrapper: run the reference driver without typing `python`.
# Windows users have katlans.bat; the standalone .exe needs no wrapper.
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if command -v python3 >/dev/null 2>&1; then
    exec python3 "$ROOT/files/katlans.py" "$@"
fi
exec python "$ROOT/files/katlans.py" "$@"
