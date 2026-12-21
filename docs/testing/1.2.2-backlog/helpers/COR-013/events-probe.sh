#!/usr/bin/env bash
# COR-013: shows that the Docker event stream used by check.py sees container lifecycle events on a machine.
# Usage: events-probe.sh OUT_FILE   (cluster up). Runs one throw-away container `cor013-probe` on m1 and counts events.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251}
OUT=$(realpath -m "${1:?out file}")
C=$LIVE_PREFIX-m1
docker exec "$C" docker events --format '{{json .}}' --filter type=container >"$OUT" 2>/dev/null &
P=$!
sleep 2
docker exec "$C" docker run --rm --name cor013-probe "$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable" true >/dev/null
sleep 2
docker exec "$C" sh -c "pkill -f 'docker events' || true"
kill $P 2>/dev/null
python3 - "$OUT" <<'PY'
import json, sys
acts = {}
for line in open(sys.argv[1]):
    a = json.loads(line).get("Action", "").split(":")[0]
    acts[a] = acts.get(a, 0) + 1
print("probe events:", acts)
PY
