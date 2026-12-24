#!/usr/bin/env bash
# VAWS-003 diagnostic: EBS lifecycle clauses 1–4, 5b and 9
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 4 t3.medium
# hops: 2
set -euo pipefail
exec bash "$(dirname "$0")/../VAWS-003/aws.sh" --only ebs
