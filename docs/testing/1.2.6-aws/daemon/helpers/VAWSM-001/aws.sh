#!/usr/bin/env bash
# VAWS-001, owner-authorized final diagnostic: preconditions and sentence 1
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 5 m7i.xlarge
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-001/run.py" a-floor-diagnostic
