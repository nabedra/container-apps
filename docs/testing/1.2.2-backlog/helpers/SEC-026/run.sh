#!/usr/bin/env bash
# SEC-026 live run. Usage: run.sh OUT_DIR [product|control]     (KEEP=1 leaves the fleet up)
# A fleet of four idle machines (fleet.sh: m1, m2, m3 become the controllers, m4 stays fresh for the restore), the check, then
# everything of the prefix is removed (machines, registry, client, network, volumes, $LIVE_WORK with the backup and the keys).
#   product:  bash run.sh OUT/product                                   (binary nca-f9505e7c)
#   control:  NCA_BIN=~/nca123/rel/mut-SEC-026 bash run.sh OUT/control control   (mutant from plain-key-unsealed.patch)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec026} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-f9505e7c} FLEET_SIZE=4
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
LABEL=${2:-product}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|control]}")
mkdir -p "$OUT"
REPO=$(cd "$SELF/../../../../.." && pwd)
cd "$REPO"
docker rm -fv "$LIVE_PREFIX-regbasic" >/dev/null 2>&1
bash "$FLEET" clean >/dev/null 2>&1
if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
echo "C: free $(df -BG /mnt/c | awk 'NR==2{print $4}')" >"$OUT/env.txt"
bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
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
    echo "python $(python3 --version 2>&1)"
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" sqlite3 --version | cut -c1-30
    docker image inspect registry:2.8.3 --format 'registry image {{.Id}}'
    uname -r
    echo "uptime $(uptime)"
} >>"$OUT/env.txt" 2>&1
python3 -B "$SELF/check.py" "$OUT" --label "$LABEL" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^[0-9:]+ (ok|FAIL|note) |^(HARNESS|PRODUCT|CONTROL)|Traceback|exit " "$OUT/stdout.log" | cut -c1-300 | tail -150
if [ -z "${KEEP:-}" ]; then
    docker rm -fv "$LIVE_PREFIX-regbasic" >/dev/null 2>&1
    bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
fi
echo "C: free $(df -BG /mnt/c | awk 'NR==2{print $4}')"
echo "uptime $(uptime)"
exit "$rc"
