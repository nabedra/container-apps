#!/usr/bin/env bash
# VUPD-002 part 2, main cluster (nca-u2): B and then C install by themselves with no API call
# (E3, E4); then at least 5 intervals with nothing new, the status read every second (E5).
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/VUPD-002/final/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
OUT=$RES/main
mkdir -p "$OUT"
cluster nca-u2 172.31.202
B=$(sha_of "$R/B60")
C=$(sha_of "$R/C60")

wait_load
mark main-start
fx up --controllers 3 --workers 0 --ingress m2 --binary "$R/A60" --serve "$R/release-A60"
mark up-done
record_facts after-up

# No API call from here to the end of the C window.
wait_load
src publish "$R/release-B60"
mark publish-B
wait_all_run "$B" 600 B || true
sleep 15
src publish "$R/release-C60"
mark publish-C
wait_all_run "$C" 600 C || true
mark no-api-window-end
# One interval of 60 s and a margin: until the next check, the last result the status names is C's `update`.
sleep 75

# Interval timing: the status is read from here on.
wait_load
mark idle-start
# shellcheck disable=SC2046
fx load start timeline timeline $(endpoints_args)
before=$(requests /release.json)
end=$((SECONDS + 600))
while [ $(($(requests /release.json) - before)) -lt 7 ] && [ "$SECONDS" -lt "$end" ]; do sleep 5; done
sleep 8
mark idle-end
record_facts idle-end
fx mx m1 nca update status </dev/null | tee "$OUT/cli-status.txt"
fx py status | tee "$OUT/sdk-status.json"
fx load stop
collect
bash "$S/observe.sh" "$OUT/observe" >"$OUT/observe.txt" 2>&1 || true
fx down
mark main-end
