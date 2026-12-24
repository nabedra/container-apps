#!/usr/bin/env bash
# VAWS-001, the negative control: nothing answers capacity.needed
# minutes: 37
# ubuntu: 24.04
# role: helpers
# workers: 1 t3.small
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-001/run.py" control
