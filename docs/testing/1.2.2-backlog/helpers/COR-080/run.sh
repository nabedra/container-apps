#!/usr/bin/env bash
# COR-080 live run. Usage: run.sh OUT_DIR
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; bash enroll.sh
# 1. egress.sh start: the outbound rule on every machine and the capture on the bridge (certificate authorities must
#    not be reachable before the first deploy);
# 2. pushes python:3.11-slim-bookworm to the cluster's fixture registry as live/py:3.11 and runs run.py;
# 3. egress.sh stop: counters, proxy logs and the capture summary.
# run.py exits 1 when a check fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor080} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
bash "$HERE/egress.sh" start "$OUT" || { echo "egress block failed: stop before deploying"; exit 3; }
if ! grep -q "exit=0" "$OUT/egress-tests.txt"; then :; else echo "a test of the rule succeeded: stop before deploying"; cat "$OUT/egress-tests.txt"; bash "$HERE/egress.sh" stop "$OUT"; exit 3; fi
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
bash "$HERE/egress.sh" stop "$OUT"
tail -n 45 "$OUT/run.log"
