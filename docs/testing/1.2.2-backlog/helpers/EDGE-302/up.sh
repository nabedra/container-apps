#!/usr/bin/env bash
# EDGE-302: a cluster of 3 or 4 machines of the fleet fixture.
#   3: m1 (init), m2, m3 join as controllers.
#   4: m1 (init), m2, m4 controllers, m3 worker; e2fsprogs and loop device nodes on each (external disks) and a fake
#      metadata service for zones.
# Usage: up.sh 3|4 LOG_FILE        env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN
set -uo pipefail
N=${1:?usage: up.sh 3|4 LOG_FILE}
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge302} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99} FLEET_SIZE=$N
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
LOG=$(realpath -m "${2:?usage: up.sh 3|4 LOG_FILE}")
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
FLEET=$REPO/docs/testing/1.2.2-backlog/helpers/shared/fleet.sh
say() { echo "$(date -u +%T) $*" | tee -a "$LOG"; }

: >"$LOG"
say "uptime $(uptime)"
say "commit $(git -C "$REPO" rev-parse HEAD)"
say "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
if docker network inspect "$LIVE_PREFIX-net" >/dev/null 2>&1; then say "network $LIVE_PREFIX-net exists"; exit 2; fi
FLEETLOG=$WORK.fleet.log
bash "$FLEET" up "$FLEETLOG" >>"$LOG" 2>&1 || { say "fleet up failed"; tail -5 "$FLEETLOG"; exit 2; }
tail -1 "$FLEETLOG" >>"$LOG"; rm -f "$FLEETLOG"
MACHINES=(); for i in $(seq "$N"); do MACHINES+=("m$i"); done
if [ "$N" = 4 ]; then
    for m in "${MACHINES[@]}"; do
        docker exec "$LIVE_PREFIX-$m" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null && which mkfs.ext4' >>"$WORK/apt.log" 2>&1 &
    done
    wait
    for m in "${MACHINES[@]}"; do
        docker exec "$LIVE_PREFIX-$m" which mkfs.ext4 >/dev/null || { say "no mkfs.ext4 on $m"; exit 2; }
        # a machine container has only the loop device nodes that existed when it started
        docker exec "$LIVE_PREFIX-$m" sh -c 'for i in $(seq 0 127); do [ -e /dev/loop$i ] || mknod /dev/loop$i b 7 $i; done'
    done
    say "e2fsprogs installed"
    cp "$HERE/imds.py" "$WORK/signals/imds.py"
    docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081
    sleep 1
    for m in "${MACHINES[@]}"; do
        printf '{"metadata_url": "http://%s.30:8081"}\n' "$LIVE_SUBNET_PREFIX" |
            docker exec -i "$LIVE_PREFIX-$m" sh -ec 'cat > /etc/nca/config.json && systemctl restart nca'
    done
    for m in "${MACHINES[@]}"; do
        for _ in $(seq 30); do docker exec "$LIVE_PREFIX-$m" test -S /run/nca/nca.sock && break; sleep 1; done
    done
    say "metadata url set, daemons restarted"
fi
PYTHONPATH=$HERE/../shared python3 - "$LOG" "$N" <<'PY'
import os, sys, time
import restore_lib as R
n = int(sys.argv[2])
def say(t): open(sys.argv[1], "a").write(time.strftime("%H:%M:%S ", time.gmtime()) + t + "\n"); print(t, flush=True)
key = R.init_cluster("m1", os.environ["LIVE_PREFIX"], "main")
say("init m1 ok")
plan = [("m2", "m1", "controller"), ("m3", "m1", "controller")] if n == 3 else \
       [("m2", "m1", "controller"), ("m4", "m2", "controller"), ("m3", "m2", "worker")]
for m, peer, role in plan:
    rc, body, took = R.join(m, peer, role)
    say(f"join {m} {role} rc={rc} {took:.1f}s")
    if rc:
        sys.exit(2)
api = R.Api(R.ip("m1"), key)
ok = R.wait_until(f"{n} machines active", lambda: R.machines_active(api, n) and len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 150)
say(f"{n} active machines, 3 voters: {bool(ok)}")
for m in api.items("/v3/machines"):
    say(f"machine {m['id']} {m['address']} role={m['role']} zone={m.get('zone')} state={m['state']}")
sys.exit(0 if ok else 2)
PY
rc=$?
for m in "${MACHINES[@]}"; do say "$m nca sha256 $(docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | cut -c1-16) $(docker exec "$LIVE_PREFIX-$m" nca --version)"; done
say "up done rc=$rc uptime $(uptime)"
exit $rc
