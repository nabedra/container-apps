#!/usr/bin/env bash
# VAWS-002, the negative control: the handler of 1.2.5
# minutes: 57
# ubuntu: 24.04
# role: helpers
# workers: 2 m7i.large
# hops: 2
set -euo pipefail
python3 -u "$(dirname "$0")/../VAWS-002/run.py" control
