#!/usr/bin/env bash
# PYFT-005, live part (needs the fixture cluster of ~/nca123/bin/live, release nca-99c364ed):
#   bash run_live.sh up        prepare and enroll the cluster (3 controllers m1, m2, m4 and the worker m3)
#   bash run_live.sh check     the check on the SDK of this clone, then the same check on the mutant copy
#   bash run_live.sh clean     remove the cluster
# Environment: LIVE_PREFIX (default nca-bl-pyft005), LIVE_SUBNET_PREFIX (default 172.31.240), LIVE_CLONE (default t11).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-005/live"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyft005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t11}
export NCA_BIN="$HOME/nca123/rel/nca-99c364ed"
MUT="${MUT:-$HOME/nca123/rel/mut-PYFT-005}"
cd "$REPO"
case "${1:-}" in
up)
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
    ;;
check)
    mkdir -p "$OUT/control"
    echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  binary $(sha256sum "$NCA_BIN" | cut -c1-16)" | tee "$OUT/run.log"
    python3 "$HERE/live_check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
    echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
    rm -rf "$MUT"; mkdir -p "$MUT"
    cp -rL sdk/python/src "$MUT/src"
    find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 "$HERE/mutate.py" "$MUT/src/nabedra_container_apps/_transport.py"
    {
        echo "== negative control on the live cluster: the same check, SDK copy with a dead pooled connection taken and one attempt =="
        diff -u sdk/python/src/nabedra_container_apps/_transport.py "$MUT/src/nabedra_container_apps/_transport.py"
        echo "mutant tree sha256 (list of file sha256s): $(cd "$MUT/src/nabedra_container_apps" && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
    } | tee "$OUT/control/run.log"
    NCA_SDK_SRC="$MUT/src" python3 "$HERE/live_check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
    rm -rf "$MUT"
    echo "== git status of the product tree (must print nothing) ==" | tee -a "$OUT/run.log"
    git status --short sdk daemon | tee -a "$OUT/run.log"
    ;;
clean)
    ~/nca123/bin/live clean
    ;;
*)
    echo "usage: run_live.sh up|check|clean" >&2
    exit 2
    ;;
esac
