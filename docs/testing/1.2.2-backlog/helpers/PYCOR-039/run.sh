#!/usr/bin/env bash
# PYCOR-039. Usage (from the clone, python3 = 3.14):
#   run.sh scripted           scripted endpoint check on the SDK of this clone
#   run.sh up                 the live cluster (4 machines, nca-99c364ed)
#   run.sh live               the live check on the SDK of this clone (about 15 minutes)
#   run.sh control            makes the mutant SDK, runs the scripted check and the live check (no CPU part) on it
#   run.sh down               removes the cluster and the mutant, lists what is left (must print nothing)
#   LIVE_PREFIX=nca-bl-pycor039 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t13 NCA_BIN=~/nca123/rel/nca-99c364ed
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor039} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.245} LIVE_CLONE=${LIVE_CLONE:-t13}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
A="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-039"
MUT="$HOME/nca123/rel/mut-PYCOR-039"
cd "$REPO"
export PYTHONDONTWRITEBYTECODE=1
header() {
    echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
    echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "uptime $(uptime)"
    echo "nproc $(nproc)"
}
case ${1:-} in
scripted)
    mkdir -p "$A/scripted"
    { header; python3 "$HERE/check.py" scripted "$A/scripted"; echo "exit code $?"; echo "uptime $(uptime)"; } 2>&1 | tee "$A/scripted/run.log"
    ;;
up)
    uptime
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
    uptime
    ;;
live)
    mkdir -p "$A/live"
    { header; python3 "$HERE/check.py" live "$A/live"; echo "exit code $?"; echo "uptime $(uptime)"; } >"$A/live/run.log" 2>&1
    tail -5 "$A/live/run.log"
    ;;
control)
    rm -rf "$MUT"; mkdir -p "$MUT" "$A/control/scripted" "$A/control/live"
    python3 "$HERE/mutant.py" sdk/python/src "$MUT/src"
    { diff -ru sdk/python/src "$MUT/src" --exclude=__pycache__; } >"$A/control/mutant.diff"
    cat "$A/control/mutant.diff"
    export NCA_SDK_SRC="$MUT/src"
    { header; python3 "$HERE/check.py" scripted "$A/control/scripted"; echo "exit code $? (must not be 0)"; echo "uptime $(uptime)"; } >"$A/control/scripted/run.log" 2>&1
    tail -4 "$A/control/scripted/run.log"
    { header; python3 "$HERE/check.py" live "$A/control/live" --skip-cpu; echo "exit code $? (must not be 0)"; echo "uptime $(uptime)"; } >"$A/control/live/run.log" 2>&1
    tail -5 "$A/control/live/run.log"
    git status --short sdk daemon
    ;;
down)
    ~/nca123/bin/live clean
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX" "$MUT"
    echo "left over with the prefix:"
    docker ps -a --format '{{.Names}}' | grep "$LIVE_PREFIX"
    docker network ls --format '{{.Name}}' | grep "$LIVE_PREFIX"
    docker volume ls --format '{{.Name}}' | grep "$LIVE_PREFIX"
    ls -d "$HOME/nca123/live-$LIVE_PREFIX" "$MUT" 2>/dev/null
    true
    ;;
*)
    echo "usage: run.sh scripted|up|live|control|down" >&2
    exit 2
    ;;
esac
