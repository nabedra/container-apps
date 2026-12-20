#!/usr/bin/env bash
# PYCOR-020. Stages (run in this order on a fixture cluster made with `live prepare` + `live enroll`):
#   scripted   the scripted part on the SDK of this clone, then on the mutant copy (host, python3)
#   product    live_check.py phase `all` in the client container (SDK of this clone, python 3.11)
#   control    live_check.py phase `observe` on the mutant copy, on the cursor and reference of `product`
# Environment: LIVE_PREFIX (nca-bl-pycor020), LIVE_SUBNET_PREFIX (172.31.251), LIVE_CLONE (t).
# Output: docs/testing/1.2.2-backlog/evidence/assets/PYCOR-020/{scripted,product,control}/
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
export CX_TIMEOUT=3000 LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN="${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}"
ASSETS="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-020"
MUT="${MUT:-$HOME/nca123/rel/mut-PYCOR-020}"
CLIENT="$LIVE_PREFIX-client"
cd "$REPO"

make_mutant() {
    rm -rf "$MUT"
    cp -rL sdk/python/src "$MUT"
    find "$MUT" -name __pycache__ -prune -exec rm -rf {} +
    python3 "$HERE/mutate.py" "$MUT/nabedra_container_apps/events.py"
    diff -u sdk/python/src/nabedra_container_apps/events.py "$MUT/nabedra_container_apps/events.py"
}

stage_scripted() {
    mkdir -p "$ASSETS/scripted"
    {
        echo "commit $(git rev-parse HEAD); python $(python3 --version 2>&1); load $(cut -d' ' -f1-3 /proc/loadavg)"
        echo "== product SDK =="
        python3 "$HERE/scripted.py"; echo "exit $?"
        echo "== mutant SDK (must fail) =="
        make_mutant > "$ASSETS/scripted/mutant.diff"
        NCA_SDK_SRC="$MUT" python3 "$HERE/scripted.py"; echo "exit $? (must not be 0)"
    } 2>&1 | tee "$ASSETS/scripted/run.log"
}

stage_live() { # name phase
    local name=$1 phase=$2
    shift 2
    mkdir -p "$ASSETS/$name"
    {
        echo "uptime at start: $(uptime)"
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        ~/nca123/bin/live client m2 env PYCOR020_SUBNET="$LIVE_SUBNET_PREFIX" "$@" python3 - "$phase" "/tmp/pycor020-$name" < "$HERE/live_check.py"
        echo "exit $?"
        echo "uptime at end: $(uptime)"
    } > "$ASSETS/$name/stdout.log" 2>&1
    docker cp "$CLIENT:/tmp/pycor020-$name/." "$ASSETS/$name/" 2>&1
    tail -25 "$ASSETS/$name/stdout.log"
}

case "${1:-}" in
scripted) stage_scripted ;;
product) stage_live product all ;;
control)
    make_mutant > /dev/null
    docker exec "$CLIENT" rm -rf /mut
    docker cp "$MUT" "$CLIENT:/mut"
    stage_live control observe env PYTHONPATH=/mut
    ;;
*) echo "usage: run.sh scripted|product|control" >&2; exit 2 ;;
esac
