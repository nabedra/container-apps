#!/usr/bin/env bash
# minutes: 30
# machines: 4
# zones: 3
# private-peers: 3
# network: customer
# judged: no
set -euo pipefail
python3 -u "$(dirname "$0")/aws_check.py"
