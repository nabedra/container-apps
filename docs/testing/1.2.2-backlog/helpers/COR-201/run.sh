#!/usr/bin/env bash
# COR-201 live run. Usage: run.sh product|control OUT_DIR     (KEEP=1 leaves the fleet up)
# A fleet of three idle machines (fleet.sh: m1, m2, m3; check.py inits m1 and joins m2 and m3 as controllers), the check, then
# everything of the prefix is removed.
#   product:  bash run.sh product OUT/product      the release binary nca-9aa443fe
#   control:  bash run.sh control OUT/control      the same check on the mutant build mut-COR-201 (helpers/COR-201/mutant.patch):
#             ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/COR-201/mutant.patch ~/nca123/rel/mut-COR-201 9aa443fe
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor201} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
MODE=${1:?usage: run.sh product|control OUT_DIR}
if [ "$MODE" = control ]; then export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-COR-201}; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-9aa443fe}; fi
export FLEET_SIZE=3
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
mkdir -p "$OUT"
REPO=$(cd "$SELF/../../../../.." && pwd)
cd "$REPO"
if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
bash "$FLEET" clean >/dev/null 2>&1
bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
{
    echo "commit $(git rev-parse HEAD)"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    python3 -B - "$REPO/sdk/python/src" <<'PY'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1]) / "nabedra_container_apps"
h = hashlib.sha256()
for p in sorted(root.rglob("*.py")):
    h.update(str(p.relative_to(root)).encode()); h.update(p.read_bytes())
print("sdk", root, "sha256 over names and bytes of all .py", h.hexdigest())
PY
    echo "python $(python3 --version 2>&1); $(openssl version)"
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    uname -r
    echo "uptime $(uptime)"
} >"$OUT/env.txt" 2>&1
python3 -B "$SELF/check.py" --out "$OUT" --mode "$MODE" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^[0-9:]+ (FAIL|PASS|HARNESS|FAILED|PASSED)|uptime at|^exit " "$OUT/stdout.log" | cut -c1-300 | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
fi
echo "uptime $(uptime)"
exit "$rc"
