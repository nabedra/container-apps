#!/usr/bin/env bash
# VAWS-002, part e: sentence 8
# minutes: 67
# ubuntu: 24.04
# role: helpers
# workers: 2 m7i.large
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-002/run.py" e
