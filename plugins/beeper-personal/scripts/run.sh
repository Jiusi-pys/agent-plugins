#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD/src"
exec .venv/bin/python -B -m beeper_personal "$@"
