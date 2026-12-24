#!/usr/bin/env bash
# VAWS-001, part b: sentence 7
# minutes: 77
# ubuntu: 24.04
# role: helpers
# workers: 2 m7i.large
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-001/run.py" b
