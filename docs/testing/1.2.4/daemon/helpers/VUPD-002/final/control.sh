#!/usr/bin/env bash
# VUPD-002 control (nca-u2c): the build without the periodic check. B published must not be
# installed within 10 minutes (E10). One start afterwards shows the release was installable.
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/VUPD-002/final/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
OUT=$RES/control
mkdir -p "$OUT"
cluster nca-u2c 172.31.213
B=$(sha_of "$R/B60")

wait_load
mark control-start
fx up --controllers 3 --workers 0 --ingress m2 --binary "$R/A60-noperiodic" --serve "$R/release-A60"
mark up-done
record_facts after-up

wait_load
src publish "$R/release-B60"
mark publish-B
wait_all_run "$B" 600 B || true
mark control-window-end
requests /release.json | tee "$OUT/release-json-requests-in-window"
fx py status | tee "$OUT/status-after-window.json"

mark start-call
fx py start | tee "$OUT/start.json"
wait_all_run "$B" 600 after-start || true
collect
bash "$S/observe.sh" "$OUT/observe" >"$OUT/observe.txt" 2>&1 || true
fx down
mark control-end
