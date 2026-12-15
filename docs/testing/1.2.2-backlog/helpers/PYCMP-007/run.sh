#!/usr/bin/env bash
# PYCMP-007: build the wheel and sdist from a copy of sdk/python, install the wheel in a fresh virtual environment,
# check that installation with mypy --strict and strict pyright, then repeat the client check with py.typed deleted.
# Usage: bash run.sh   (any directory; needs ~/nca123/venv with mypy, pyright and build; python3 = 3.14)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "$HERE/check.py" "$@"
echo "exit code $?"
