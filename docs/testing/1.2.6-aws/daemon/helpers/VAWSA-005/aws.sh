#!/usr/bin/env bash
# VAWS-005 diagnostic: criterion 2
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 3 t3.medium
set -euo pipefail
exec bash "$(dirname "$0")/../VAWS-005/aws.sh" --only 2
