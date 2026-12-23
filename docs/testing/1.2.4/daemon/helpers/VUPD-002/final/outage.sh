#!/usr/bin/env bash
# VUPD-002 part 2, second cluster (nca-u2b): the source stopped for 3 intervals (E6, E7), then
# Updates(automatic=False) for 5 intervals (E8) and start (E9).
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/VUPD-002/final/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
OUT=$RES/outage
mkdir -p "$OUT"
cluster nca-u2b 172.31.212
B=$(sha_of "$R/B60")
C=$(sha_of "$R/C60")

# Distinct scheduled checks with result unreachable after time $1, as the status showed them.
failed_checks() {
    python3 -I - "$WORK/out/timeline.jsonl" "$1" <<'PY'
import json, sys
seen = set()
for line in open(sys.argv[1]):
    try:
        u = json.loads(line).get("update")
    except ValueError:
        continue
    c = u and u.get("last_check")
    if c and c["result"] == "unreachable" and c["at"] > float(sys.argv[2]):
        seen.add(c["at"])
print(len(seen))
PY
}

# Whether the last status read says idle with no target.
idle() {
    python3 -I - "$WORK/out/timeline.jsonl" <<'PY'
import json, sys
last = None
for line in open(sys.argv[1]):
    try:
        entry = json.loads(line)
    except ValueError:
        continue
    if entry.get("kind") == "status" and entry.get("ok"):
        last = entry["update"]
sys.exit(not (last and last["state"] == "idle" and last["target"] is None))
PY
}

wait_load
mark outage-start
fx up --controllers 3 --workers 0 --ingress m2 --binary "$R/A60" --serve "$R/release-A60"
mark up-done
# shellcheck disable=SC2046
fx load start timeline timeline $(endpoints_args)

wait_load
# Stop right after a scheduled check has been answered.
before=$(requests /release.json)
end=$((SECONDS + 200))
while [ "$(requests /release.json)" = "$before" ] && [ "$SECONDS" -lt "$end" ]; do sleep 1; done
sleep 8
record_facts stop-begin
stopped_at=$(date +%s.%3N)
src stop
mark source-stopped
src publish "$R/release-B60"
mark publish-B-while-stopped
end=$((SECONDS + 600))
started=$SECONDS
while [ "$SECONDS" -lt "$end" ]; do
    [ "$(failed_checks "$stopped_at")" -ge 3 ] && [ $((SECONDS - started)) -ge 180 ] && break
    sleep 5
done
echo "failed checks while stopped: $(failed_checks "$stopped_at")"
record_facts stop-end
sleep 5
mark source-resuming
src resume
mark source-resumed
wait_all_run "$B" 600 B || true

end=$((SECONDS + 120))
until idle || [ "$SECONDS" -ge "$end" ]; do sleep 3; done
sleep 75

wait_load
fx py declare --source "$(src url)" --manual | tee "$OUT/declare.json"
mark declared-manual
record_facts manual-begin
src publish "$R/release-C60"
mark publish-C-manual
sleep 330
record_facts manual-end
mark manual-window-end
fx py status | tee "$OUT/status-manual.json"
fx mx m1 nca update status </dev/null | tee "$OUT/cli-status-manual.txt"

wait_load
mark start-call
fx py start | tee "$OUT/start.json"
wait_all_run "$C" 600 C || true
sleep 20
fx py status | tee "$OUT/status-after-start.json"
mark outage-part-done
fx load stop
collect
bash "$S/observe.sh" "$OUT/observe" >"$OUT/observe.txt" 2>&1 || true
fx down
mark outage-end
