#!/usr/bin/env bash
# SEC-202 live run. Usage: run.sh product|control OUT_DIR [SEEDS]     (KEEP=1 leaves the fleet up; TRIAL=1 reuses a fleet that is up)
# A fleet of five idle machines (shared/fleet.sh: controllers m1, m2, m4, workers m3, m5) on the release binary below, the check
# (check.py enrols them, makes the fixtures of every seed and runs the matrix), then everything of the prefix is removed.
#   product:  bash run.sh product OUT/product            (seeds 0-19)
#   control:  NCA_BIN=$HOME/nca123/rel/mut-SEC-202 bash run.sh control OUT/control 0-1   (the same check on the mutant daemon)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec202} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-77423c0a} FLEET_SIZE=5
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
} >"$OUT/env.txt" 2>&1
if [ -n "${TRIAL:-}" ]; then NOENROLL=--no-enroll; else NOENROLL=; fi
python3 -B "$SELF/check.py" --out "$OUT" --mode "$MODE" --seeds "$SEEDS" $NOENROLL >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^(FAIL|HARNESS|FAULT|PASS|FAILED)|uptime at|exit |=== seed" "$OUT/stdout.log" | cut -c1-260 | tail -80
if [ -z "${KEEP:-}" ] && [ -z "${TRIAL:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
fi
echo "uptime $(uptime)"
exit "$rc"
