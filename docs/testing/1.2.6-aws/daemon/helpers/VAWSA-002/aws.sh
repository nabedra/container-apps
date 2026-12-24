#!/usr/bin/env bash
# VAWS-002, part a: cases 1 and 2
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 1 m7i.xlarge
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-002/run.py" a
