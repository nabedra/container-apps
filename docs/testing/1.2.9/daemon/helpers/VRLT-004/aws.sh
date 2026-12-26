#!/usr/bin/env bash
# minutes: 30
# machines: 8
# zones: 3
# private-peers: 3
# network: launcher
# judged: no
set -euo pipefail
umask 077
root=$(pwd)
PYTHONPATH="$root/sdk/python/src" python3 -u "$(dirname "$0")/aws_check.py"
