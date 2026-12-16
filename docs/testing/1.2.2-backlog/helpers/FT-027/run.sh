#!/usr/bin/env bash
# FT-027 live run. Usage: run.sh OUT_DIR
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; bash enroll.sh
# 1. egress.sh start: the outbound rule on every machine and the capture on the bridge (no certificate authority may be
#    reachable before the first deploy);
# 2. pushes python:3.11-slim-bookworm to the cluster's fixture registry as live/py:3.11, runs run.py, then analyse.py;
# 3. egress.sh stop: counters, proxy logs and the capture summary.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft027} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.244} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
bash "$HERE/egress.sh" start "$OUT" || { echo "egress block failed: stop before deploying"; exit 3; }
if grep -q "exit=0" "$OUT/egress-tests.txt"; then echo "a test of the rule succeeded: stop before deploying"; cat "$OUT/egress-tests.txt"; bash "$HERE/egress.sh" stop "$OUT"; exit 3; fi
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
for m in m1 m2 m3; do
  docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null | grep -i ' WARN \| ERROR ' | gzip -9 >"$OUT/nca-warnings-$m.log.gz"
done
bash "$HERE/egress.sh" stop "$OUT"
python3 "$HERE/analyse.py" "$OUT" >"$OUT/analyse.stdout" 2>&1
cat "$OUT/analyse.stdout" | tail -n 80
