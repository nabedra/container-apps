#!/usr/bin/env bash
# VAWS-003 diagnostic: clauses 3, 4 and 9, abrupt EC2 loss, volume growth and 13 disks
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 4 t3.medium
# hops: 2
set -euo pipefail
exec bash "$(dirname "$0")/../VAWS-003/aws.sh" --only 3 4 9
