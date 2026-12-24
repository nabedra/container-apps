#!/usr/bin/env bash
# The smoke run of VING-004's check: every part once and short, the control started. It judges nothing.
# minutes: 50
# timed: yes
# judged: no
# build: old 5deee38c
# build: control docs/testing/1.2.6/daemon/helpers/VING-004/control.patch
set -euo pipefail
here=$(cd "$(dirname "$0")/../VING-004" && pwd)
RUNS=1 SECS=10 WARM=3 DOMAINS=200 bash "$here/run.sh" "$RECORD_OUT/product" "$NCA_BIN_old" "$NCA_BIN"
TESTS="h1-rate h1tls-rate h2-rate" RUNS=1 SECS=10 WARM=3 DOMAINS=0 bash "$here/run.sh" "$RECORD_OUT/control" "$NCA_BIN_old" "$NCA_BIN_control"
# The judge finds its fields (its verdicts on samples this short are not the record's).
python3 -I "$here/judge.py" "$RECORD_OUT/product" --runs 1 >"$RECORD_OUT/judge-on-samples.txt" || true
echo "== samples: product"
cat "$RECORD_OUT/product/results.jsonl"
echo "== samples: control"
grep -- '-rate' "$RECORD_OUT/control/results.jsonl"
echo "== judge on the samples"
cat "$RECORD_OUT/judge-on-samples.txt"
