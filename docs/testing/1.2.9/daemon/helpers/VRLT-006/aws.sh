#!/usr/bin/env bash
# network: installer
# machines: 4
# zones: 3
# private-peers: 3
# minutes: 30
# judged: no
set -euo pipefail
python3 "$(dirname "$0")/probe.py"
