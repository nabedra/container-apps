#!/usr/bin/env bash
# SEC-028 live run. Usage: run.sh product|control OUT_DIR [SEEDS]     (KEEP=1 leaves the fleet up; TRIAL=1 reuses a fleet that is up)
# A fleet of seven idle machines (shared/fleet.sh, FLEET_SIZE=7) on the binary below; check.py enrols them (m1 init, m2 and m3 controllers =
# 3 voters, m4 and m5 controllers = 2 standbys, m6 and m7 controllers = 2 members that relay), makes the fixtures and runs the
# seeds; then everything of the prefix is removed.
#   product:  bash run.sh product OUT/product            (seeds 0-19, nca-18e390aa)
#   control:  NCA_BIN=$HOME/nca123/rel/mut-SEC-028 bash run.sh control OUT/control 0   (the same check on the mutant daemon, one seed)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec028} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-18e390aa} FLEET_SIZE=7
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
MODE=${1:?usage: run.sh product|control OUT_DIR [SEEDS]}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR [SEEDS]}")
SEEDS=${3:-0-19}
mkdir -p "$OUT"
REPO=$(cd "$SELF/../../../../.." && pwd)
cd "$REPO"
if [ -z "${TRIAL:-}" ]; then
    if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
        echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
    fi
    bash "$FLEET" clean >/dev/null 2>&1
    bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
fi
{
    echo "commit $(git rev-parse HEAD)"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "python $(python3 --version 2>&1); $(openssl version)"
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m4" nca --version
    uname -r
    echo "uptime $(uptime)"
    echo "disk C: free $(df -BG /mnt/c | tail -1 | awk '{print $4}')"
} >"$OUT/env.txt" 2>&1
if [ -n "${TRIAL:-}" ]; then NOENROLL=--no-enroll; else NOENROLL=; fi
python3 -B "$SELF/check.py" --out "$OUT" --mode "$MODE" --seeds "$SEEDS" $NOENROLL >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^(FAIL|HARNESS|FAULT|PASS|FAILED)|uptime at|exit |=== seed|^ok " "$OUT/stdout.log" | cut -c1-260 | tail -80
if [ -z "${KEEP:-}" ] && [ -z "${TRIAL:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
fi
echo "uptime $(uptime)"
echo "disk C: free $(df -BG /mnt/c | tail -1 | awk '{print $4}')"
exit "$rc"
