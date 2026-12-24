#!/usr/bin/env bash
# VAWS-003: disks on real AWS. EXPECTED.md says what counts; check.py does it.
# Two hops are for the control only, the handler of 1.2.5: check.py keeps the product at one.
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 4 t3.medium
# hops: 2
set -euo pipefail
python3 -u "$(dirname "$0")/check.py" "$@"
