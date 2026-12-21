#!/usr/bin/env bash
# EDGE-015 live run. Usage: run.sh multi|single product|control OUT_DIR
#   multi:  the fixture's 4 Docker machines (controllers m1, m2, m4, worker m3): parts A and B (B only for `product`).
#   single: one fresh machine (m1, `nca init`, nothing joined): part C.
#   product: NCA_BIN, default ~/nca123/rel/nca-2d68f36e (sha256 a7b7366b...).
#   control: ~/nca123/rel/mut-EDGE-015, built with
#            ~/nca123/bin/mutant helpers/EDGE-015/empty-differs-from-omitted.patch ~/nca123/rel/mut-EDGE-015 2d68f36e
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh cluster is made for every run and removed
# afterwards unless KEEP=1. The admin key of `nca init` goes to the key file of the fixture only and never into a log.
# Exit 0 when every expectation holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge015} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
SHAPE=${1:?usage: run.sh multi|single product|control OUT_DIR}
MODE=${2:?usage: run.sh multi|single product|control OUT_DIR}
OUT=$(realpath -m "${3:?usage: run.sh multi|single product|control OUT_DIR}")
PY=${PY:-python3}
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-015; EXTRA=(--control); else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2d68f36e}; EXTRA=(); fi
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
FLEET=$REPO/docs/testing/1.2.2-backlog/helpers/shared/fleet.sh
clean() { if [ "$SHAPE" = single ]; then FLEET_SIZE=1 bash "$FLEET" clean >/dev/null 2>&1; else "$LIVE" clean >/dev/null 2>&1; fi; }
clean
if [ "$SHAPE" = single ]; then
    FLEET_SIZE=1 bash "$FLEET" up "$OUT/bringup.log" || { tail -5 "$OUT/bringup.log"; exit 2; }
    # nca init prints the admin key: it goes nowhere.
    docker exec "$LIVE_PREFIX-m1" nca --json init --name "$LIVE_PREFIX" --advertise "$LIVE_SUBNET_PREFIX.11:7400" >/dev/null 2>"$OUT/init.err" || { echo "init failed"; head -c 300 "$OUT/init.err"; exit 2; }
    for _ in $(seq 1 60); do
        docker exec "$LIVE_PREFIX-m1" nca --json machines 2>/dev/null | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=1 or i[0]["state"]!="active")' && break
        sleep 2
    done
else
    { "$LIVE" prepare && "$LIVE" enroll; } >"$OUT/bringup.log" 2>&1 || { tail -5 "$OUT/bringup.log"; exit 2; }
fi
{
    echo "shape $SHAPE mode $MODE"; echo "commit $(git -C "$REPO" rev-parse HEAD)"
    echo "binary $NCA_BIN"; sha256sum "$NCA_BIN"
    docker exec "$LIVE_PREFIX-m1" nca --version
    uptime
    echo "host docker $(docker version --format '{{.Server.Version}}')"
    echo "machine docker $(docker exec "$LIVE_PREFIX-m1" docker version --format '{{.Server.Version}}')"
    echo "python $($PY --version)"
    echo "sdk tree sha256 $(cd "$REPO/sdk/python/src" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "$f"; cat "$f"; done | sha256sum | cut -d' ' -f1)"
    echo "host fs"; df -B1 --output=avail,size,target / /mnt/c | cat
} >"$OUT/env.txt" 2>&1
cd "$REPO"
"$PY" "$HERE/check.py" --mode "$SHAPE" --out "$OUT" "${EXTRA[@]}" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
{ echo "check exit $rc"; uptime; git status --short sdk daemon aws-handler; echo "(an empty list above: the product tree is unchanged)"; } >>"$OUT/env.txt"
if [ -z "${KEEP:-}" ]; then clean; fi
exit "$rc"
