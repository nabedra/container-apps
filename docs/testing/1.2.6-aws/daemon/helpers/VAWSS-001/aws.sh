#!/usr/bin/env bash
# VAWS-001, part c diagnostic: Debian, Amazon Linux and cleanup
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 3 m7i.large
# workers: 1 t4g.medium
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-001/run.py" c-diagnostic
