#!/usr/bin/env bash
# VTLS-001 on a test machine (scripts/aws/check): the product, then 1.2.5, which must fail (1) or (2).
# minutes: 40
# timed: yes
# build: control 361a196e64622b0004191610d63097677e32d4d5
set -euo pipefail
here=$(dirname "$0")
mkdir -p "$RECORD_OUT"
control_failed() { # OUT: the control answered and was wrong. NOT OBSERVED does not count.
  python3 -I -c 'import json,sys; r=json.load(open(sys.argv[1])); sys.exit(not (r.get("1")=="FAIL" or r.get("2")=="FAIL"))' "$1"
}
control() { # BINARY
  bash "$here/run.sh" control "$1" "$RECORD_OUT/control" 2>&1 | tee "$RECORD_OUT/control.log" || true
  control_failed "$RECORD_OUT/control/results.json" ||
    { echo "the control did not fail (1) or (2): the check proves nothing"; return 1; }
  echo "the control failed (1) or (2), as it must"
}

if [ -z "${NCA_BIN_control:-}" ]; then
  # A trial while the product is 1.2.5 itself (run with --command, which builds no control).
  case $("$NCA_BIN" --version) in
    *1.2.5*) control "$NCA_BIN"; exit ;;
    *) echo "no control build"; exit 1 ;;
  esac
fi
product=0
bash "$here/run.sh" product "$NCA_BIN" "$RECORD_OUT/product" 2>&1 | tee "$RECORD_OUT/product.log" || product=1
control "$NCA_BIN_control"
[ "$product" = 0 ] || { echo "the product failed"; exit 1; }
echo "the product passed every sentence and the control failed, as it must"
