#!/usr/bin/env bash
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/FT-026/run.sh: waits for the certificate in the ingress's state directory.
# FT-026 live run. Usage: run.sh OUT_DIR        (MODE=control for the negative control: baseline and phase 1 only, shorter)
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; bash up.sh LOG   (five machines)
# 1. egress.sh start: the outbound rule on every machine and the capture on the bridge (no certificate authority is
#    reachable before the first deploy);
# 2. the daemons of m4 and m5 log at debug level (NCA_LOG=debug through a systemd drop-in), which is where the daemon logs
#    each configuration it posts to the proxy ("Caddy config loaded") and each worker authorization it accepts;
# 3. pushes python:3.11-slim-bookworm to the cluster's fixture registry as live/py:3.11, deploys the app (setup.py);
# 4. run.py: baseline, phase 1, heal, baseline, phase 2 (all of it with the load running);
# 5. egress.sh stop: counters, proxy logs and the capture summary; analyse.py: the checks.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft026} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
git -C "$HERE" rev-parse HEAD >"$OUT/commit.txt"
bash "$HERE/egress.sh" start "$OUT" || { echo "egress block failed: stop before deploying"; exit 3; }
if grep -q "exit=0" "$OUT/egress-tests.txt"; then echo "a test of the rule succeeded: stop before deploying"; cat "$OUT/egress-tests.txt"; bash "$HERE/egress.sh" stop "$OUT"; exit 3; fi
for m in m4 m5; do
    docker exec "$(ctr $m)" sh -c 'mkdir -p /etc/systemd/system/nca.service.d && printf "[Service]\nEnvironment=NCA_LOG=debug\n" >/etc/systemd/system/nca.service.d/log.conf && systemctl daemon-reload && systemctl restart nca'
done
sleep 20
for m in m4 m5; do docker exec "$(ctr $m)" nca --json status | python3 -c 'import json,sys; d=json.load(sys.stdin); print(sys.argv[1], d["daemon"], d["local"]["view_age_ms"])' "$m"; done
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/setup.py" 1 >"$OUT/setup.log" 2>&1 || { echo "setup failed"; tail -5 "$OUT/setup.log"; }
# the proxy's own certificate for the first route: wait until its root exists on m4 and the route answers
for i in $(seq 40); do
    docker exec "$(ctr m4)" sh -c 'ls /var/lib/nca-ingress/certificates/*.json' >/dev/null 2>&1 && break
    sleep 3
done
sleep 10
python3 "$HERE/run.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
bash "$HERE/egress.sh" stop "$OUT"
tail -n 30 "$OUT/run.log"
python3 "$HERE/analyse.py" "$OUT" $([ "${MODE:-full}" = control ] && echo --control) 2>&1 | tee "$OUT/analysis.txt" | tail -n 80
