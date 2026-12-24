#!/usr/bin/env bash
# VAWS-003 diagnostic: clause 3, abrupt EC2 loss with the original two workers
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 4 t3.medium
# hops: 2
set -euo pipefail
exec bash "$(dirname "$0")/../VAWS-003/aws.sh" --only 3
