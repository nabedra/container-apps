#!/usr/bin/env bash
# VING-004. Caddy alone takes about 60 minutes, the counted run with ours in turns about 90 (much of it waiting
# for TIME_WAIT of the test before).
# minutes: 120
# timed: yes
#
# Caddy's side is the release build of release/1.2.5, the other side the build under test. While 1.2.6 does not
# exist the product of this branch is 1.2.5 itself: then only Caddy is measured, every comparison says
# NOT OBSERVED and the check ends failed.
# To fill in when 1.2.6 exists, as header lines of this file (no space before the colon):
#   build: old 361a196e                                  the Caddy side, then in $NCA_BIN_old
#   build: control <this directory>/control.patch        the row's control: 5 ms in each request must fail (2)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
old=${NCA_BIN_old:-$NCA_BIN}
ours=()
[ -z "${NCA_BIN_old:-}" ] || ours=("$NCA_BIN")
trial=1
[ ${#ours[@]} -eq 0 ] || trial=
SLOW=$trial bash "$here/run.sh" "$RECORD_OUT/product" "$old" "${ours[@]}"
code=0
python3 -I "$here/judge.py" "$RECORD_OUT/product" | tee "$RECORD_OUT/verdict.txt" || code=1
if [ -s "$RECORD_OUT/product/slow.jsonl" ]; then
  echo "== trial: the same judge on Caddy with 5 ms added must fail (2)"
  python3 -I "$here/judge.py" "$RECORD_OUT/product" --system slow | grep ' (2)' | tee "$RECORD_OUT/trial.txt" || true
  [ "$(grep -c '^FAIL' "$RECORD_OUT/trial.txt")" = 3 ] && echo "the trial failed (2), as it must" ||
    { echo "THE TRIAL DID NOT FAIL (2)"; code=1; }
fi
# When the control build exists: run it here with RUNS=1 DOMAINS=0 and exit 1 unless (2) says FAIL.
exit $code
