#!/usr/bin/env bash
# VROLL-001: a new version answers as soon as it is ready. EXPECTED.md says what counts.
# `old` is the release build of 1.2.5, the negative control: it must FAIL (1) and (6).
# minutes: 45
# timed: yes
# build: old 5deee38c
set -uo pipefail
here=$(dirname "$0")
mkdir -p "$RECORD_OUT"
export PATH=$PATH:/usr/sbin

product=0
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" || product=$?
bash "$here/run.sh" "$NCA_BIN_old" "$RECORD_OUT/control" || true

echo "---- the product"
cat "$RECORD_OUT/product/result.txt" 2>/dev/null | grep -E '^(PASS|FAIL|NOT OBSERVED) ' || echo "NOT OBSERVED: no result"
echo "---- the control, 1.2.5"
cat "$RECORD_OUT/control/result.txt" 2>/dev/null | grep -E '^(PASS|FAIL|NOT OBSERVED) ' || echo "NOT OBSERVED: no result"
control=0
python3 -I -c 'import json,sys; v=json.load(open(sys.argv[1])); sys.exit(not (v["1"] == v["6"] == "FAIL"))' \
    "$RECORD_OUT/control/verdicts.json" 2>/dev/null || control=1
if [ "$control" = 0 ]; then echo "PASS control: 1.2.5 fails (1) and (6)"; else echo "FAIL control: 1.2.5 does not fail both (1) and (6)"; fi
echo "product: exit $product, control: $control"
[ "$product" = 0 ] && [ "$control" = 0 ]
