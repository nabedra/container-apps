#!/usr/bin/env bash
# On a free GitHub runner (record.yml), with the binary that it built: 4 CPUs, 16 GB. `count` and `count2` are
# the counted runs, only when the coordinator says so. `parts` and `steps` are dry starts: no attempt, and they judge nothing.
#   runner.sh parts LETTERS       the cases of VROLL-005 once each, with a full minute before each deploy
#   runner.sh count LETTERS       one counted part of VROLL-005, as its aws.sh has it
#   runner.sh count2              VROLL-002 with the product, and the wrong numbers of (5), as its aws.sh has it
#   runner.sh steps               the steps of VROLL-002 that have to hit the first second of a trial, with short pauses
#   runner.sh first               the control of VROLL-005 (b, e, i), for a build with VROLL-003/control.patch
#   runner.sh second              the control of VROLL-002 (a), for a build with one of its two patches
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
export NCA_BIN=$root/daemon/target/release/nca PYTHONDONTWRITEBYTECODE=1 PATH=$PATH:/usr/sbin
mkdir -p "$RECORD_OUT"
sha256sum "$NCA_BIN" | cut -c1-16
while sleep 10; do echo "$(date -u +%T) $(cat /proc/loadavg) $(grep '^cpu ' /proc/stat)" >>"$RECORD_OUT/load.log"; done &
watch=$!
case $1 in
parts) TRY=1 DEPLOYS=1 STABLE=62 AFTER=${AFTER:-60} bash "$here/../VROLL5A-1/part.sh" "$2" ;;
count) env -u TRY bash "$here/../VROLL5A-1/part.sh" "$2" ;;
count2)
    check=$root/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002
    env -u CASES -u STABLE -u WINDOW -u DEPLOYS -u PARTS -u STEPS bash "$check/run.sh" "$NCA_BIN" "$RECORD_OUT/product" product
    first=$?
    python3 "$check/judge.py" "$RECORD_OUT/product" others >"$RECORD_OUT/product/others.txt"
    others=$?
    tail -n 1 "$RECORD_OUT/product/others.txt"
    echo "product: $first, wrong numbers: $others (0: as it has to be)"
    [ "$first" = 0 ] && [ "$others" = 0 ]
    ;;
steps) CASES=a DEPLOYS=2 STABLE=15 WINDOW=5 STEPS="cases ten eight kill" PARTS="main cut" \
    bash "$root/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh" "$NCA_BIN" "$RECORD_OUT/steps" product ;;
first) bash "$root/docs/testing/1.3.0-rollouts/daemon/helpers/VROLL-005/run.sh" "$NCA_BIN" "$RECORD_OUT/control" control ;;
second) bash "$root/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh" "$NCA_BIN" "$RECORD_OUT/control" control ;;
esac
code=$?
kill "$watch"
gzip -f "$RECORD_OUT"/*/*.jsonl 2>/dev/null
echo "$* ended with $code"
[ "$1" = parts ] || [ "$1" = steps ] || exit "$code"
