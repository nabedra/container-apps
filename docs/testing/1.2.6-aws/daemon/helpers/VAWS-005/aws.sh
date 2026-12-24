#!/usr/bin/env bash
# VAWS-005: one's own logic beside the AWS helpers, on real AWS. EXPECTED.md says what counts.
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 3 t3.medium
set -euo pipefail
python3 -u "$(dirname "$0")/check.py" "$@"
