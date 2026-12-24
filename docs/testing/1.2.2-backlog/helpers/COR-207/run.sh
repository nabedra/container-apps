#!/usr/bin/env bash
# COR-207 live run. Usage: run.sh product|control OUT_DIR
#   product: the release binary nca-f9505e7c. Five fresh clusters one after the other (part 2, one argument order each); the first one
#            also holds parts 1, 3 and 4. Prefix nca-bl-cor207, subnet 172.31.243.
#   control: the same part 1 on the mutant build, one cluster:
#            ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/COR-207/commit-one-by-one.patch ~/nca123/rel/mut-COR-207 f9505e7c
# Run from anywhere; run it under `nice`. The cluster is the fixture's (`live prepare`, `live enroll`: controllers m1, m2, m4, worker m3).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor207} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
MODE=${1:?usage: run.sh product|control OUT_DIR}
if [ "$MODE" = control ]; then export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-COR-207}; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-f9505e7c}; fi
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
mkdir -p "$OUT"
REPO=$(cd "$SELF/../../../../.." && pwd)
cd "$REPO"
LIVE=~/nca123/bin/live

up() {  # up TAG: a fresh cluster
    if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
        echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
    fi
    { echo "load $(cut -d' ' -f1-3 /proc/loadavg)"; $LIVE prepare && $LIVE enroll; } >"$OUT/up-$1.log" 2>&1 || { tail -5 "$OUT/up-$1.log"; exit 2; }
    echo "cluster $1 up: $(tail -1 "$OUT/up-$1.log"); $(uptime)"
}
down() {
    $LIVE clean >/dev/null 2>&1
    rm -rf "$LIVE_WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$LIVE_WORK" && echo present || echo absent)"
}
env_txt() {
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
        echo "python $(python3 --version 2>&1); $(sqlite3 --version 2>&1 | cut -d' ' -f1 | head -1) (host)"
        docker version --format 'host docker {{.Server.Version}}'
        docker exec "$LIVE_PREFIX-m1" nca --version
        docker exec "$LIVE_PREFIX-m1" sqlite3 --version | cut -d' ' -f1
        uname -r
        echo "uptime $(uptime)"
    } >"$OUT/env.txt" 2>&1
}

rc=0
if [ "$MODE" = control ]; then
    up control
    env_txt
    python3 -B "$SELF/part1.py" --control --out "$OUT/part1" >"$OUT/part1.stdout.log" 2>&1
    rc=$?
    grep -E "^[0-9:]+ (FAIL|HARNESS|----|control|uptime at|exit)" "$OUT/part1.stdout.log" | cut -c1-260 | tail -30
    down
    echo "uptime $(uptime)"
    exit "$rc"
fi

for k in 1 2 3 4 5; do
    up "$k"
    [ "$k" = 1 ] && env_txt
    python3 -B "$SELF/part2.py" run --k "$k" --out "$OUT/part2" >"$OUT/part2-$k.stdout.log" 2>&1
    r2=$?; echo "part 2 order $k exit $r2; $(uptime)"
    [ "$r2" -gt "$rc" ] && rc=$r2
    if [ "$k" = 1 ]; then
        python3 -B "$SELF/part1.py" --out "$OUT/part1" >"$OUT/part1.stdout.log" 2>&1
        r1=$?; echo "part 1 exit $r1; $(uptime)"
        [ "$r1" -gt "$rc" ] && rc=$r1
        python3 -B "$SELF/part34.py" --out "$OUT/part34" >"$OUT/part34.stdout.log" 2>&1
        r3=$?; echo "parts 3 and 4 exit $r3; $(uptime)"
        [ "$r3" -gt "$rc" ] && rc=$r3
    fi
    if [ "$k" = 5 ]; then
        python3 -B "$SELF/part2.py" compare --out "$OUT/part2" >"$OUT/part2-compare.stdout.log" 2>&1
        rc2=$?; echo "part 2 comparison exit $rc2"
        [ "$rc2" -gt "$rc" ] && rc=$rc2
    fi
    down
done
for f in part1 part34 part2; do
    grep -hE "^[0-9:]+ (FAIL|HARNESS|----|failed expectations|reported|exit)" "$OUT"/$f*.log 2>/dev/null | cut -c1-260 | tail -40
done
echo "uptime $(uptime)"
exit "$rc"
