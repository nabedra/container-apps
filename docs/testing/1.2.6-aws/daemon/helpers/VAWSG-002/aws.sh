#!/usr/bin/env bash
# VAWS-002 extra diagnostic: case 5 controller-off, criterion 7 only
# minutes: 45
# ubuntu: 24.04
# role: helpers
# workers: 1 m7i.large
set -euo pipefail
exec python3 -u "$(dirname "$0")/../VAWS-002/run.py" d-off
