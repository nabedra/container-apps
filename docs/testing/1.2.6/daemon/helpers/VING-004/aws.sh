#!/usr/bin/env bash
# VING-004. About 100 minutes, much of it waiting for TIME_WAIT of the test before.
# minutes: 150
# timed: yes
# build: old 5deee38c
# build: control docs/testing/1.2.6/daemon/helpers/VING-004/control.patch
#
# $NCA_BIN is 1.2.6, the commit under test. `old` is the release build of 1.2.5 as released: its daemon drives
# Caddy. `control` is the product with 5 ms of waiting in each request: (2) must fail on it.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
code=0
bash "$here/run.sh" "$RECORD_OUT/product" "$NCA_BIN_old" "$NCA_BIN"
python3 -I "$here/judge.py" "$RECORD_OUT/product" | tee "$RECORD_OUT/verdict.txt" || code=1

echo "== negative control: 5 ms in each request must fail (2)"
TESTS="h1-rate h1tls-rate h2-rate" RUNS=1 DOMAINS=0 bash "$here/run.sh" "$RECORD_OUT/control" "$NCA_BIN_old" "$NCA_BIN_control"
python3 -I "$here/judge.py" "$RECORD_OUT/control" --runs 1 | grep ' (2)' | tee "$RECORD_OUT/control.txt" || true
if [ "$(grep -c '^FAIL' "$RECORD_OUT/control.txt")" = 3 ]; then echo "the control failed (2), as it must"
else echo "THE CONTROL DID NOT FAIL (2)"; code=1; fi
exit $code
