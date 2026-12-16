#!/usr/bin/env bash
# PYEDGE-001, live part. Stages (WSL):
#   bash run.sh up        3 controllers (m1, m2, m4) and a worker (m3) on release nca-99c364ed
#   bash run.sh real      check.py with the SDK of this clone                      -> assets/PYEDGE-001/real/
#   bash run.sh control   check.py with a patched copy of the SDK (mutate.py)      -> assets/PYEDGE-001/control/
#   bash run.sh down      remove the cluster, the mutant, the work folder and the /etc/hosts line; print what is left
# check.py runs on the WSL host (Python 3.11). The host reaches the machines at 172.31.253.1x. The client under test uses
# a host name that /etc/hosts maps to m2, so that a name lookup is possible; the other clients use the address.
# The key is read from the work folder into the environment of the one process and is never printed.
#
# Expected for the control, written before it ran: check.py exits non-zero; the closed-client sentences fail (calls after
# close() open a connection and record socket events, the watch and follow do not end within 2 s or reconnect, ss shows a
# connection after the close); the sentences that do not depend on the reconnect (the audit hook sees a connect and a
# lookup before the close, a second close() raises nothing, the cluster is unchanged, local objects stay usable) pass.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pyedge001 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t3
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
SUB=$LIVE_SUBNET_PREFIX
MUT=$HOME/nca123/rel/mut-PYEDGE-001
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-001"
PY=$HOME/.local/bin/python3.11
HOSTNAME_A=nca-bl-pyedge001-m2.test
cd "$REPO"

run_check() { # run_check TAG SRC OUTDIR
    NCA_ENDPOINT="https://$HOSTNAME_A:7400" NCA_ENDPOINT_IP="https://$SUB.12:7400" NCA_ENDPOINT_2="https://$SUB.14:7400" \
        NCA_API_KEY="$(cat "$WORK/api_key")" NCA_FIXTURE_IMAGE="$SUB.29:5000/live/busybox:stable" \
        PYEDGE1_HOSTNAME="$HOSTNAME_A" PYEDGE1_EXPECTED="$HERE/../PYCOR-012/expected.txt" PYEDGE1_PROCESS_NAME=check.py \
        PYTHONPATH="$2" PYTHONDONTWRITEBYTECODE=1 "$PY" -u "$HERE/check.py" "$1" "$3"
}

hosts_add() {
    grep -q " $HOSTNAME_A\$" /etc/hosts || echo "$SUB.12 $HOSTNAME_A" | sudo tee -a /etc/hosts >/dev/null
}

hosts_del() {
    sudo sed -i "/^$SUB\.12 $HOSTNAME_A\$/d" /etc/hosts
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
    if docker network ls -q | while read n; do docker network inspect "$n" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}'; done | tr ' ' '\n' | grep -q "^$SUB\."; then
        echo "subnet $SUB is in use"; exit 2
    fi
    # The fixture's prepare and enroll, sourced (as fleet.sh does), with `--admin-san` on init (see enroll.sh).
    (
        export LIVE_WORK=$WORK ADMIN_SAN=$HOSTNAME_A
        ENROLL="$HERE/enroll.sh"   # live.sh reassigns HERE
        # shellcheck disable=SC1091
        source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
        source "$ENROLL"
        set +eu +o pipefail
        prepare 2>&1 | tail -2
        enroll_san 2>&1 | tail -3
    )
    "$LIVE" cli m1 cluster status | "$PY" -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "revision", s["revision"])' | tee -a "$OUT/up.log"
    "$LIVE" cli m1 machines | "$PY" -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]' | tee -a "$OUT/up.log"
    ;;
real)
    mkdir -p "$OUT/real"
    hosts_add
    { echo "uptime $(uptime)"; run_check r "$REPO/sdk/python/src" "$OUT/real"; echo "exit $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$OUT/real/run.log"
    ;;
control)
    mkdir -p "$OUT/control"
    hosts_add
    rm -rf "$MUT"; mkdir -p "$MUT"
    cp -rL "$REPO/sdk/python/src" "$MUT/src"
    find "$MUT/src" -name __pycache__ -type d -prune -exec rm -rf {} +
    "$PY" "$HERE/mutate.py" "$MUT/src" "$REPO/sdk/python/src" | tee "$OUT/control/mutant.diff"
    { echo "uptime $(uptime)"; run_check c "$MUT/src" "$OUT/control"; echo "exit $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$OUT/control/run.log"
    echo "git diff of the product after the control: $(git diff --stat -- sdk daemon | wc -l) lines"
    ;;
down)
    hosts_del
    "$LIVE" clean >/dev/null 2>&1
    rm -rf "$MUT" "$WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l); mutant $(test -e "$MUT" && echo present || echo removed); work folder $(test -e "$WORK" && echo present || echo removed); hosts line $(grep -c " $HOSTNAME_A\$" /etc/hosts)"
    echo "uptime $(uptime)"
    ;;
*)
    echo "usage: run.sh up|real|control|down" >&2; exit 2
    ;;
esac
