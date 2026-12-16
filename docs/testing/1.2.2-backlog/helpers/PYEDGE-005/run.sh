#!/usr/bin/env bash
# PYEDGE-005, live part. Stages (WSL, about 15 minutes in all):
#   bash run.sh up        3 controllers (m1, m2, m4) and a worker (m3) on release nca-99c364ed
#   bash run.sh real      check.py with the SDK of this clone                  -> assets/PYEDGE-005/real/
#   bash run.sh control   check.py with a patched copy of the SDK (mutant.py)  -> assets/PYEDGE-005/control/
#     Expected for the control, written before it ran: the 84 cases of D-*, R, M, MD, J, W, P, V2 and C fail (the stale call raises
#     nothing, writes no If-Match or no review token, and the cluster changes; in C both clients win); the 15 cases of S, V1, X
#     and Q-* pass as in the real run (they do not depend on a condition the SDK sends; X and Q use the CLI binary or no condition).
#   bash run.sh down      remove the cluster, the mutant and the work folder; print what is left under the prefix
# check.py runs on the WSL host (Python 3.11): the nca binary cannot run in the fixture's client container (glibc), and the
# CLI is one of the two "other clients". The host reaches the machines at 172.31.253.1x. The key is read from the work folder
# into the environment of the one process and is never printed.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pyedge005 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t3
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
SUB=$LIVE_SUBNET_PREFIX
MUT=$HOME/nca123/rel/mut-PYEDGE-005
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-005"
PY=$HOME/.local/bin/python3.11
cd "$REPO"

run_check() { # run_check TAG SRC OUTDIR
    NCA_ENDPOINT="https://$SUB.12:7400" NCA_API_KEY="$(cat "$WORK/api_key")" NCA_FIXTURE_IMAGE="$SUB.29:5000/live/busybox:stable" \
        PYTHONPATH="$2" PYTHONDONTWRITEBYTECODE=1 "$PY" "$HERE/check.py" "$1" "$3" "$NCA_BIN" "https://$SUB.14:7400"
}

case ${1:-} in
up)
    mkdir -p "$OUT"
    {
        echo "commit $(git rev-parse HEAD)"
        echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | LC_ALL=C sort | xargs -I{} sh -c 'printf "%s\n" {}; cat {}' | sha256sum | cut -d' ' -f1)"
        echo "uptime $(uptime)"
    } | tee "$OUT/up.log"
    if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$SUB\."; then
        echo "subnet $SUB is in use"; exit 2
    fi
    "$LIVE" prepare 2>&1 | tail -2
    "$LIVE" enroll 2>&1 | tail -3
    "$LIVE" cli m1 cluster status | "$PY" -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "revision", s["revision"])' | tee -a "$OUT/up.log"
    "$LIVE" cli m1 machines | "$PY" -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]' | tee -a "$OUT/up.log"
    ;;
real)
    mkdir -p "$OUT/real"
    { echo "uptime $(uptime)"; run_check r "$REPO/sdk/python/src" "$OUT/real"; echo "exit $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$OUT/real/run.log"
    ;;
control)
    mkdir -p "$OUT/control"
    rm -rf "$MUT"; mkdir -p "$MUT"
    cp -rL "$REPO/sdk/python/src" "$MUT/src"
    find "$MUT/src" -name __pycache__ -type d -prune -exec rm -rf {} +
    "$PY" "$HERE/mutate.py" "$MUT/src" "$REPO/sdk/python/src" | tee "$OUT/control/mutant.diff"
    { echo "uptime $(uptime)"; run_check c "$MUT/src" "$OUT/control"; echo "exit $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$OUT/control/run.log"
    echo "git diff of the product after the control: $(git diff --stat -- sdk daemon | wc -l) lines"
    ;;
down)
    "$LIVE" clean >/dev/null 2>&1
    rm -rf "$MUT" "$WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l); mutant $(test -e "$MUT" && echo present || echo removed); work folder $(test -e "$WORK" && echo present || echo removed)"
    echo "uptime $(uptime)"
    ;;
*)
    echo "usage: run.sh up|real|control|down" >&2; exit 2
    ;;
esac
