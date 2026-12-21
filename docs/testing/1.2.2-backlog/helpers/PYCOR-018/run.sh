#!/usr/bin/env bash
# PYCOR-018. Usage (cluster up with up.sh, same LIVE_PREFIX and LIVE_SUBNET_PREFIX):
#   run.sh scripted   the scripted-endpoint check on the SDK of this clone, then on the mutant (the control)
#   run.sh live       the live check, groups X, Y, Z of 10 runs, on the SDK of this clone
#   run.sh control    the live check, group X, on the mutant SDK (stop writes the whole spec read earlier)
# Output goes to docs/testing/1.2.2-backlog/evidence/assets/PYCOR-018/.
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor018} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
A="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-018"
cd "$REPO"
export PYTHONDONTWRITEBYTECODE=1
case ${1:-} in
scripted)
    mkdir -p "$A/scripted" "$A/control"
    {
        echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
        echo "uptime $(uptime)"
        echo "== scripted check on the SDK of this clone =="
        python3 "$HERE/scripted.py" --out "$A/scripted"
        echo "exit code $?"
        echo "uptime $(uptime)"
    } 2>&1 | tee "$A/scripted/run.log"
    T="$(mktemp -d /tmp/nca-bl-pycor018.XXXXXX)"
    python3 "$HERE/mutant.py" sdk/python/src "$T/src"
    {
        echo "== negative control: scripted check on the mutant SDK =="
        diff -ru sdk/python/src "$T/src" --exclude=__pycache__
        NCA_SDK_SRC="$T/src" python3 "$HERE/scripted.py" --out "$A/control"
        echo "exit code $? (must not be 0)"
    } 2>&1 | tee "$A/control/scripted-run.log"
    rm -rf "$T"
    git status --short sdk daemon
    ;;
live)
    mkdir -p "$A/live"
    {
        echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
        sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -c1-16
        echo "uptime $(uptime)"
    } >"$A/live/run.log"
    PYTHONPATH="$REPO/sdk/python/src" python3 "$HERE/live_check.py" "$A/live" --groups X,Y,Z --runs 10 --workers 5 >>"$A/live/run.log" 2>&1
    echo "exit code $?" >>"$A/live/run.log"
    echo "uptime $(uptime)" >>"$A/live/run.log"
    ;;
live-z-rerun)
    # The one rerun: group Z again, after the harness raised TypeError at its last check (a keyword named `ok`).
    mkdir -p "$A/live-z-rerun"
    {
        echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
        sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -c1-16
        echo "uptime $(uptime)"
    } >"$A/live-z-rerun/run.log"
    PYTHONPATH="$REPO/sdk/python/src" python3 "$HERE/live_check.py" "$A/live-z-rerun" --groups Z --runs 10 --workers 5 >>"$A/live-z-rerun/run.log" 2>&1
    echo "exit code $?" >>"$A/live-z-rerun/run.log"
    echo "uptime $(uptime)" >>"$A/live-z-rerun/run.log"
    ;;
control)
    mkdir -p "$A/control/live"
    T="$(mktemp -d /tmp/nca-bl-pycor018.XXXXXX)"
    python3 "$HERE/mutant.py" sdk/python/src "$T/src"
    {
        echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
        echo "uptime $(uptime)"
        diff -ru sdk/python/src "$T/src" --exclude=__pycache__
    } >"$A/control/live/run.log" 2>&1
    PYTHONPATH="$T/src" python3 "$HERE/live_check.py" "$A/control/live" --groups X --runs 10 --workers 5 >>"$A/control/live/run.log" 2>&1
    echo "exit code $? (must not be 0)" >>"$A/control/live/run.log"
    echo "uptime $(uptime)" >>"$A/control/live/run.log"
    rm -rf "$T"
    git status --short sdk daemon >>"$A/control/live/run.log"
    ;;
*)
    echo "usage: run.sh scripted|live|live-z-rerun|control" >&2
    exit 2
    ;;
esac
