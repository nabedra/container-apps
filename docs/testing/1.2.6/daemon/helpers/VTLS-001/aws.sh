#!/usr/bin/env bash
# VTLS-001 on a test machine (scripts/aws/check): the product, then 1.2.5, which must fail (1) or (2).
# minutes: 40
# timed: yes
# build: control 5deee38c9d8b1dcaa351215aa1e5163ee8bb3224
set -euo pipefail
here=$(dirname "$0")
mkdir -p "$RECORD_OUT"
mode=full # "smoke": only shows that every part works, judges nothing (EXPECTED.md, "The smoke run")

control_failed() { # OUT: the control answered and was wrong. NOT OBSERVED does not count.
  python3 -I -c 'import json,sys; r=json.load(open(sys.argv[1])); sys.exit(not (r.get("1")=="FAIL" or r.get("2")=="FAIL"))' "$1"
}
run() { # product|control BINARY
  bash "$here/run.sh" "$1" "$2" "$RECORD_OUT/$1" "$mode" 2>&1 | tee "$RECORD_OUT/$1.log"
}

[ -n "${NCA_BIN_control:-}" ] || { echo "no control build"; exit 1; }
if [ "$mode" = smoke ]; then
  rc=0
  run product "$NCA_BIN" || rc=1
  run control "$NCA_BIN_control" || rc=1
  exit "$rc"
fi
product=0
run product "$NCA_BIN" || product=1
run control "$NCA_BIN_control" || true
control_failed "$RECORD_OUT/control/results.json" ||
  { echo "the control did not fail (1) or (2): the check proves nothing"; exit 1; }
echo "the control failed (1) or (2), as it must"
[ "$product" = 0 ] || { echo "the product failed"; exit 1; }
echo "the product passed every sentence and the control failed, as it must"
