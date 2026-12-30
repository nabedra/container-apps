#!/usr/bin/env bash
# minutes: 25
# timed: yes
# ubuntu: 24.04
# build: control docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-003/control.patch
# build: control2 docs/testing/1.3.0-rollouts/daemon/helpers/VROLL-002/control.patch
#
# A dry start of what ../VROLL5A-1, ../VROLL5B-1 and ../VROLL-002 need on a test machine. It is no attempt and judges nothing.
# VROLL-005: one deploy of (e) with short pauses, with the product and with its control. VROLL-002: a cluster and case (a) with
# short pauses, then k3s if there is time. Sentences read NOT OBSERVED or FAIL here, because the pauses are too short for them.
# Exit 0 only means that every step got as far as writing down what it saw.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
"$NCA_BIN_control2" --version
sha256sum "$NCA_BIN" "$NCA_BIN_control" "$NCA_BIN_control2" | cut -c1-16

TRY=1 DEPLOYS=1 STABLE=30 AFTER=10 bash "$here/../VROLL5A-1/part.sh" "e" control || true
echo "VROLL-005 is over after $SECONDS s"

second() { # NAME BINARY MODE PARTS
    PARTS=$4 STEPS=cases CASES=a STABLE=15 WINDOW=5 PYTHONDONTWRITEBYTECODE=1 \
        bash "$root/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh" "$2" "$RECORD_OUT/$1" "$3" || true
    echo "$1 is over after $SECONDS s"
}
parts=main
[ "$SECONDS" -gt 840 ] || parts="main k3s"
second second "$NCA_BIN" product "$parts"

bad=0
for f in product/deploys.jsonl.gz control/deploys.jsonl.gz product/result.txt product/others.txt control/result.txt \
    second/main/data.jsonl second/result.txt; do
    if [ -s "$RECORD_OUT/$f" ]; then echo "there: $f"; else echo "MISSING: $f"; bad=1; fi
done
if [ "$parts" = "main k3s" ]; then [ -s "$RECORD_OUT/second/k3s/k3s.json" ] && echo "there: k3s" || { echo "MISSING: k3s"; bad=1; }; fi
exit "$bad"
