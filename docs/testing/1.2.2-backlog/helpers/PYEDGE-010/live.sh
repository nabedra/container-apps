#!/usr/bin/env bash
# PYEDGE-010 live step: bring up the fixture cluster, build the resources the lists need, record the raw answers.
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE exported (the cluster is the record's own: nca-bl-pyedge010).
# Usage: bash live.sh up | setup | record | clean
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
case "${1:-}" in
    up) ~/nca123/bin/live prepare && ~/nca123/bin/live enroll ;;
    setup) python3 "$HERE/record.py" setup ;;
    record) python3 "$HERE/record.py" record ;;   # writes evidence/assets/PYEDGE-010/recordings
    clean) ~/nca123/bin/live clean ;;
    *) echo "usage: live.sh up|setup|record|clean" >&2; exit 2 ;;
esac
