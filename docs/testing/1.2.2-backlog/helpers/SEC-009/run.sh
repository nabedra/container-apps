#!/usr/bin/env bash
# SEC-009 live run. Usage: run.sh product|mutant OUT_DIR      (KEEP=1 leaves the fleet up; ONLY_SEED=N runs one seed)
# A fleet of 7 idle machines (fleet.sh, FLEET_SIZE=7), enrolled as 7 controllers by enroll.py (3 voters, 2 standbys, 2 members),
# then check.py (20 seeds), then everything of the prefix is removed.
#   product:  bash run.sh product OUT/product                    NCA_BIN = ~/nca123/rel/nca-2d68f36e (release build of 2d68f36e)
#   mutant:   bash run.sh mutant OUT/mutant                      NCA_BIN = ~/nca123/rel/mut-SEC-009 (build it first, see below)
#   build:    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/SEC-009/mutant.patch ~/nca123/rel/mut-SEC-009 2d68f36e
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t14}
export FLEET_SIZE=7 LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
case $MODE in
product) export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2d68f36e} ;;
mutant) export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-SEC-009} ;;
*) echo "mode must be product or mutant"; exit 2 ;;
esac
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
mkdir -p "$OUT"
REPO=$(cd "$SELF/../../../../.." && pwd)
cd "$REPO"
bash "$FLEET" clean >/dev/null 2>&1   # only what carries this prefix: a leftover of an earlier run
if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
bash "$FLEET" clean >/dev/null 2>&1
nice -n 10 bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
nice -n 10 python3 -B "$SELF/enroll.py" >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; bash "$FLEET" clean >/dev/null 2>&1; exit 2; }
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
ARGS=(--out "$OUT" --mode "$MODE")
[ -n "${ONLY_SEED:-}" ] && ARGS+=(--only-seed "$ONLY_SEED")
python3 -B "$SELF/check.py" "${ARGS[@]}" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^(FAIL|FAULT|checks:|seed )|uptime|exit " "$OUT/stdout.log" | cut -c1-300 | tail -60
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
fi
echo "uptime $(uptime)"
exit "$rc"
