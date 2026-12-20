#!/usr/bin/env bash
# PYCOR-034, live part. Stages (WSL):
#   bash run.sh up        3 controllers (m1, m2, m4) and a worker (m3) on release nca-2b0f1eaa
#   bash run.sh real      check.py with the SDK of this clone                     -> assets/PYCOR-034/real/
#   bash run.sh control   check.py with a patched copy of the SDK (mutate.py)     -> assets/PYCOR-034/control/
#   bash run.sh down      remove the cluster, the SDK copy and the work folder; print what is left
# check.py runs on the WSL host (Python 3.11) with the host's route to the cluster subnet. The admin key is read from the
# work folder into the one process and never printed. Extra arguments after the stage go to check.py (--only).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pycor034 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t4
export NCA_BIN=$HOME/nca123/rel/nca-2b0f1eaa
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
SUB=$LIVE_SUBNET_PREFIX
MUT=$HOME/nca123/rel/mut-PYCOR-034
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-034"
PY=$HOME/.local/bin/python3.11
cd "$REPO"

run_check() { # run_check TAG SRC OUTDIR [check.py arguments]
    local tag=$1 src=$2 out=$3
    shift 3
    NCA_SDK_SRC="$src" PYTHONDONTWRITEBYTECODE=1 "$PY" -u "$HERE/check.py" --tag "$tag" --out "$out" "$@"
}

stage=${1:-}
shift || true
case $stage in
up)
    mkdir -p "$OUT"
    {
        echo "commit $(git rev-parse HEAD)"
        echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | LC_ALL=C sort | xargs -I{} sh -c 'printf "%s\n" {}; cat {}' | sha256sum | cut -d' ' -f1)"
        echo "python $("$PY" --version 2>&1) $(openssl version) docker $(docker version --format '{{.Server.Version}}')"
        echo "uptime $(uptime)"
    } | tee "$OUT/up.log"
    if docker network ls -q | while read n; do docker network inspect "$n" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}'; done | tr ' ' '\n' | grep -q "^$SUB\."; then
        echo "subnet $SUB is in use"; exit 2
    fi
    "$LIVE" prepare 2>&1 | tail -2
    "$LIVE" enroll 2>&1 | tail -3
    "$LIVE" cli m1 cluster status | "$PY" -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "leader", s.get("leader_id"), "machines", s["machine_count"], "quorum", s["quorum_available"], "revision", s["revision"])' | tee -a "$OUT/up.log"
    "$LIVE" cli m1 machines | "$PY" -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]' | tee -a "$OUT/up.log"
    echo "uptime $(uptime)" | tee -a "$OUT/up.log"
    ;;
real)
    dir=$OUT/real
    mkdir -p "$dir"
    { echo "uptime $(uptime)"; run_check r "$REPO/sdk/python/src" "$dir" "$@"; echo "exit $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$dir/stdout.log"
    ;;
control)
    mkdir -p "$OUT/control"
    rm -rf "$MUT"; mkdir -p "$MUT"
    cp -rL "$REPO/sdk/python/src" "$MUT/src"
    find "$MUT/src" -name __pycache__ -type d -prune -exec rm -rf {} +
    "$PY" "$HERE/mutate.py" "$MUT/src"
    diff -u "$REPO/sdk/python/src/nabedra_container_apps/_deployment.py" "$MUT/src/nabedra_container_apps/_deployment.py" >"$OUT/control/mutant.diff"
    { echo "uptime $(uptime)"; run_check k "$MUT/src" "$OUT/control" "$@"; echo "exit $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$OUT/control/stdout.log"
    echo "git diff of the product after the control: $(git diff --stat -- sdk daemon aws-handler | wc -l) lines"
    ;;
down)
    "$LIVE" clean >/dev/null 2>&1
    rm -rf "$MUT" "$WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l); mutant $(test -e "$MUT" && echo present || echo removed); work folder $(test -e "$WORK" && echo present || echo removed)"
    echo "uptime $(uptime)"
    ;;
*)
    echo "usage: run.sh up|real|control|down [check.py arguments]" >&2; exit 2
    ;;
esac
