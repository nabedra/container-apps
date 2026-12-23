#!/usr/bin/env bash
# VLINK-002 on a test machine (scripts/aws/check): the product, the build with an added route, the control.
# minutes: 90
# judged: no
# build: probe docs/testing/1.2.5/daemon/helpers/VLINK-002/probe.patch
# build: control docs/testing/1.2.5/daemon/helpers/VLINK-002/final/control.patch
set -euo pipefail
trap 'cp -r .run/out/. "$RECORD_OUT/" || true' EXIT
run() {
    bash "$(dirname "$0")/final/run.sh" "$1" "$2" 2>&1 | tee "$RECORD_OUT/$1.log"
    grep -q '^check.py exit 0' "$RECORD_OUT/$1.log" || { echo "$1 did not run to its end"; exit 1; }
}
run main "$NCA_BIN"
run probe "$NCA_BIN_probe"
run control "$NCA_BIN_control"
