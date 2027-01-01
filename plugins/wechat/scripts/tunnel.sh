#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD/src"
if [ "${1:-}" = "check" ]; then
    exec .venv/bin/python -B scripts/check_tunnel.py
fi
exec .venv/bin/python -B -m beeper_personal.tunnel "$@"
