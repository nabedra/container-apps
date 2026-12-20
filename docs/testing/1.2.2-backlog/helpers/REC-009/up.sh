#!/usr/bin/env bash
# REC-009: the cluster of the check. 5 machines (m1, m2, m4 controllers; m3, m5 workers) of the fleet fixture, e2fsprogs
# on each (the daemon makes the file system of a blank disk), a fake metadata service that gives machines a zone
# (m1, m3: rec009-a; m2, m4, m5: rec009-b), then init and joins. m3 joins with the label rec009=holder.
# Usage: up.sh LOG_FILE        env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN (default ~/nca123/rel/nca-9aa443fe)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t17}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-9aa443fe} FLEET_SIZE=5
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
LOG=$(realpath -m "${1:?usage: up.sh LOG_FILE}")
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
FLEET=$REPO/docs/testing/1.2.2-backlog/helpers/shared/fleet.sh
say() { echo "$(date -u +%T) $*" | tee -a "$LOG"; }

: >"$LOG"
say "uptime $(uptime)"
say "binary $NCA_BIN $(sha256sum "$NCA_BIN" | cut -c1-16)"
if docker network inspect "$LIVE_PREFIX-net" >/dev/null 2>&1; then say "network $LIVE_PREFIX-net exists"; exit 2; fi
bash "$FLEET" up "$LOG.fleet" >>"$LOG" 2>&1 || { say "fleet up failed"; tail -5 "$LOG.fleet"; exit 2; }
tail -2 "$LOG.fleet" >>"$LOG"
for m in m1 m2 m3 m4 m5; do
    docker exec "$LIVE_PREFIX-$m" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null && which mkfs.ext4' >>"$LOG" 2>&1 &
done
wait
say "e2fsprogs installed"
for m in m1 m2 m3 m4 m5; do  # a machine container has only the loop device nodes that existed when it started
    docker exec "$LIVE_PREFIX-$m" sh -c 'for i in $(seq 0 127); do [ -e /dev/loop$i ] || mknod /dev/loop$i b 7 $i; done'
done
cp "$HERE/imds.py" "$WORK/signals/imds.py"
docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081
sleep 1
for m in m1 m2 m3 m4 m5; do
    printf '{"metadata_url": "http://%s.30:8081"}\n' "$LIVE_SUBNET_PREFIX" |
        docker exec -i "$LIVE_PREFIX-$m" sh -ec 'cat > /etc/nca/config.json && systemctl restart nca'
done
for m in m1 m2 m3 m4 m5; do
    for _ in $(seq 30); do docker exec "$LIVE_PREFIX-$m" test -S /run/nca/nca.sock && break; sleep 1; done
done
say "metadata url set, daemons restarted"
export PYTHONPATH=$HERE/../shared
python3 - "$LOG" <<'PY'
import os, sys, time
sys.path.insert(0, os.path.join(os.environ["PYTHONPATH"]))
import restore_lib as R
def say(t): open(sys.argv[1], "a").write(time.strftime("%H:%M:%S ", time.gmtime()) + t + "\n"); print(t, flush=True)
key = R.init_cluster("m1", os.environ["LIVE_PREFIX"], "main")
say("init m1 ok")
for m, peer, role, labels in (("m2", "m1", "controller", None), ("m4", "m2", "controller", None),
                              ("m3", "m2", "worker", {"rec009": "holder"}), ("m5", "m2", "worker", None)):
    rc, body, took = R.join(m, peer, role, labels)
    say(f"join {m} {role} rc={rc} {took:.1f}s")
    if rc:
        sys.exit(2)
api = R.Api(R.ip("m1"), key)
ok = R.wait_until("5 machines active", lambda: R.machines_active(api, 5), 120)
say(f"five active machines: {bool(ok)}")
for m in api.items("/v3/machines"):
    say(f"machine {m['id']} {m['address']} role={m['role']} zone={m.get('zone')} state={m['state']} labels={m.get('labels')}")
PY
rc=$?
say "up done rc=$rc uptime $(uptime)"
exit $rc
