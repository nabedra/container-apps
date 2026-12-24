#!/usr/bin/env bash
# VLINK-003 on a test machine (scripts/aws/check): the product, then (3) on the control.
# minutes: 75
# judged: no
# build: control docs/testing/1.2.5/daemon/helpers/VLINK-003/control.patch
set -euo pipefail
trap 'cp -r ~/nca127/live-nca-l3/out/res "$RECORD_OUT/full" || true
    cp -r ~/nca127/live-nca-l3-control/out/res "$RECORD_OUT/control" || true' EXIT
run() {
    bash "$(dirname "$0")/final/run.sh" "$1" "$2" 2>&1 | tee "$RECORD_OUT/$1.log"
    grep -q '^check.py exit 0' "$RECORD_OUT/$1.log" || { echo "$1 did not run to its end"; exit 1; }
}
run full "$NCA_BIN"
run control "$NCA_BIN_control"
