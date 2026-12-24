#!/usr/bin/env bash
# VAWS-001, part a: sentences 1 to 6 and 9
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 5 m7i.xlarge
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-001/run.py" a
