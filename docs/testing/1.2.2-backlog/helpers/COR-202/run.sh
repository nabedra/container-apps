#!/usr/bin/env bash
# COR-202 live run. Usage: run.sh product|control OUT_DIR     (KEEP=1 leaves the cluster up; SKIP_UP=1 uses a cluster that is up)
#   product:  the release binary nca-77423c0a
#   control:  the same check on the mutant build mut-COR-202 (follower-accepts-read-key.patch):
#             ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/COR-202/follower-accepts-read-key.patch ~/nca123/rel/mut-COR-202 77423c0a
# The cluster is the fixture's (`live prepare`, `live enroll`: controllers m1, m2, m4, worker m3) plus m5, a cluster of its own.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor202} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
MODE=${1:?usage: run.sh product|control OUT_DIR}
if [ "$MODE" = control ]; then export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-COR-202}; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-77423c0a}; fi
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
mkdir -p "$OUT"
REPO=$(cd "$SELF/../../../../.." && pwd)
cd "$REPO"
LIVE=~/nca123/bin/live
if [ -z "${SKIP_UP:-}" ]; then
    if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
        echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
    fi
    { echo "load $(cut -d' ' -f1-3 /proc/loadavg)"; $LIVE prepare && $LIVE enroll; } >"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
fi
bash "$SELF/m5.sh" up >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; exit 2; }
{
    echo "commit $(git rev-parse HEAD)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    python3 -B - "$REPO/sdk/python/src" <<'PY'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1]) / "nabedra_container_apps"
h = hashlib.sha256()
for p in sorted(root.rglob("*.py")):
    h.update(str(p.relative_to(root)).encode()); h.update(p.read_bytes())
print("sdk sha256 over names and bytes of all .py of nabedra_container_apps", h.hexdigest())
PY
    echo "python $(python3 --version 2>&1); $(openssl version)"
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    uname -r
    echo "uptime $(uptime)"
} >"$OUT/env.txt" 2>&1
python3 -B "$SELF/check.py" --out "$OUT" ${SEEDS:+--seeds "$SEEDS"} $([ "$MODE" = control ] && echo --control) >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^[0-9:]+ (FAIL|HARNESS|----|failed|control|uptime at|exit)|^exit " "$OUT/stdout.log" | cut -c1-300 | tail -60
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/m5.sh" down
    $LIVE clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
fi
echo "uptime $(uptime)"
exit "$rc"
