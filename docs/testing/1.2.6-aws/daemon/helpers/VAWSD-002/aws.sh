#!/usr/bin/env bash
# VAWS-002, part d: case 5
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 2 m7i.large
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-002/run.py" d
