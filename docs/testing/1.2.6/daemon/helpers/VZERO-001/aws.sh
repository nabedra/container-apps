#!/usr/bin/env bash
# minutes: 55
# timed: yes
# VZERO-001: the whole 1.2.5 check (its control is one of its observations; it also runs VZERO-002's live
# steps on the same cluster, which are not judged here).
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
bash docs/testing/1.2.5/daemon/helpers/VZERO-001/final/runner.sh "$OUT/check"
echo "the check exited $?"
python3 -B "$HELPERS/shared-older/observations.py" "$OUT/check/results.json" VZERO-001
