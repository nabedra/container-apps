#!/usr/bin/env bash
# COR-016: a fresh cluster of 3 machines, all controllers, of the fleet fixture: m1 (init), m2 and m3 join.
# Usage: up.sh LOG_FILE        env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor016} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99} FLEET_SIZE=3
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
LOG=$(realpath -m "${1:?usage: up.sh LOG_FILE}")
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
PYTHONPATH=$HERE/../shared python3 - "$LOG" <<'PY'
import os, sys, time
import restore_lib as R
def say(t): open(sys.argv[1], "a").write(time.strftime("%H:%M:%S ", time.gmtime()) + t + "\n"); print(t, flush=True)
key = R.init_cluster("m1", os.environ["LIVE_PREFIX"], "main")
say("init m1 ok")
for m in ("m2", "m3"):
    rc, body, took = R.join(m, "m1", "controller")
    say(f"join {m} controller rc={rc} {took:.1f}s")
    if rc:
        sys.exit(2)
api = R.Api(R.ip("m1"), key)
ok = R.wait_until("3 machines active", lambda: R.machines_active(api, 3) and len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 150)
say(f"3 active machines, 3 voters: {bool(ok)}")
for m in api.items("/v3/machines"):
    say(f"machine {m['id']} {m['address']} role={m['role']} state={m['state']}")
sys.exit(0 if ok else 2)
PY
rc=$?
for m in m1 m2 m3; do say "$m nca sha256 $(docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | cut -c1-16) $(docker exec "$LIVE_PREFIX-$m" nca --version)"; done
say "up done rc=$rc uptime $(uptime)"
exit $rc
