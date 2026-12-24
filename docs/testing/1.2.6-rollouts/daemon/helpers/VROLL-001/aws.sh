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
if [ -e "$RECORD_OUT/product" ] || [ -e "$RECORD_OUT/control" ]; then
    echo "Use a fresh output directory for VROLL-001"
    exit 2
fi
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" 1.2.6 || product=$?
bash "$here/run.sh" "$NCA_BIN_old" "$RECORD_OUT/control" 1.2.5 || true

echo "---- the product"
cat "$RECORD_OUT/product/result.txt" 2>/dev/null | grep -E '^(PASS|FAIL|NOT OBSERVED) ' || echo "NOT OBSERVED: no result"
echo "---- the control, 1.2.5"
cat "$RECORD_OUT/control/result.txt" 2>/dev/null | grep -E '^(PASS|FAIL|NOT OBSERVED) ' || echo "NOT OBSERVED: no result"
control=0
python3 -I - "$RECORD_OUT/control/verdicts.json" <<'PY' || control=$?
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
verdicts = json.loads(path.read_text()) if path.is_file() else {}
first, volume = (verdicts.get(n, "NOT OBSERVED") for n in ("1", "6"))
print(f"INFO control: 1.2.5 (1) {first}, (6) {volume}")
if (first, volume) == ("FAIL", "FAIL"):
    print("PASS control: 1.2.5 failed (1) and (6)")
elif "PASS" in (first, volume):
    print("FAIL control: 1.2.5 met a limit it was expected to fail")
    sys.exit(1)
else:
    print("NOT OBSERVED control: both required failures were not observed")
    sys.exit(2)
PY
echo "product: exit $product, control: $control"
[ "$product" = 0 ] && [ "$control" = 0 ]
