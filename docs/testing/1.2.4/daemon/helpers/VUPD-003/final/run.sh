#!/usr/bin/env bash
# VUPD-003. Usage (from a file or directly with bash, never piped into bash):
#
#   run.sh main OUT              the nine cases on one cluster of release A, then release B
#   run.sh control OUT BINARY    case 1 on a cluster of BINARY (A without the signature check)
#
# The cases of make_cases.sh must exist. Records only; evaluate.py judges.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
S=$HERE/../../shared/final
export FIX_PREFIX=nca-u3 FIX_SUBNET=172.31.203
W=$HOME/nca127/live-$FIX_PREFIX
CASES=${CASES:-$HOME/nca127/rel/f-u3/cases}
UPD=$HOME/nca127/rel/updF
QUIET=$HOME/nca127/bin/quiet
M1=https://$FIX_SUBNET.11:7400
E="--endpoint $M1 --endpoint https://$FIX_SUBNET.12:7400 --endpoint https://$FIX_SUBNET.13:7400"

mode=$1
OUT=$(realpath -m "$2")
mkdir -p "$OUT"

say() { printf '%s %s | load %s\n' "$(date +%H:%M:%S)" "$*" "$(cut -d' ' -f1-3 /proc/loadavg)"; }
cluster() { bash "$S/cluster.sh" "$@"; }
source_() { bash "$S/source.sh" "$@"; }
# grep -c prints 0 itself when nothing matches.
failed_events() { grep -c '"type": "update.machine_failed"' "$W/out/timeline.jsonl" || true; }

observe() { bash "$S/observe.sh" "$1" --since "$T0" --app probe >"$1.txt" 2>&1; }

deploy_once() {
    cluster py deploy --count 1 --apps 1 --app probe --ready-timeout 120 >"$1" 2>&1
}

start_call() {
    docker run --rm --name "$FIX_PREFIX-start" --user "$(id -u):$(id -g)" --network "$FIX_PREFIX-net" \
        -v "$ROOT/sdk/python:/sdk:ro" -v "$HERE:/mine:ro" -v "$W/api_key:/key:ro" \
        -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 \
        python:3.11-slim-bookworm python -u /mine/start.py "$M1" >"$1" 2>&1
}

rss() { # rss OUTFILE before|after : the daemon's memory on each machine
    local m
    for m in m1 m2 m3; do
        cluster mx "$m" sh -c '
            pid=$(systemctl show nca -P MainPID)
            echo "pid=$pid"
            if [ "$0" = before ]; then
                if echo 5 >/proc/$pid/clear_refs; then echo clear_refs=ok; else echo clear_refs=failed; fi
            fi
            grep -E "^(VmRSS|VmHWM):" /proc/$pid/status' "$2" </dev/null >"$1.$m" 2>&1
    done
}

snapshot_events() { cp "$W/out/timeline.jsonl" "$1/timeline.jsonl"; }

bring_up() { # bring_up BINARY
    "$QUIET" wait
    say "cluster up on $1 ($(sha256sum "$1" | cut -c1-12))"
    cluster up --binary "$1" --controllers 3 --workers 0 --manual || { say "bring-up failed"; exit 1; }
    T0=$(date +%s)
    echo "$T0" >"$OUT/t0"
    cluster load start timeline timeline $E
    say "first deploy of the probe app"
    deploy_once "$OUT/deploy-baseline.txt"
    mkdir -p "$OUT/baseline"
    observe "$OUT/baseline"
    snapshot_events "$OUT/baseline"
    cat "$OUT/baseline.txt"
}

one_case() { # one_case NAME
    local name=$1 d=$OUT/$1 before_failed
    mkdir -p "$d"
    "$QUIET" wait
    say "case $name"
    before_failed=$(failed_events)
    case $name in
    c8)
        source_ start other
        source_ publish "$CASES/c1" other
        source_ redirect "https://$FIX_SUBNET.41:8443"
        ;;
    *) source_ publish "$CASES/$name" ;;
    esac
    [ "$name" != c9 ] || rss "$d/rss-before" before
    start_call "$d/start.json"
    [ "$name" != c9 ] || rss "$d/rss-after" after
    cat "$d/start.json" | cut -c1-600
    case $name in
    c4 | c5)
        local i
        for i in $(seq 180); do
            [ "$(failed_events)" -gt "$before_failed" ] && break
            sleep 1
        done
        say "new update.machine_failed events: $(($(failed_events) - before_failed))"
        ;;
    esac
    sleep 15
    deploy_once "$d/deploy.txt"
    cluster py status >"$d/status.json" 2>&1
    observe "$d/after"
    snapshot_events "$d"
    cp "$W/src/source/access.log" "$d/source-access.log"
    if [ "$name" = c8 ]; then
        cp "$W/src/other/access.log" "$d/other-access.log"
        source_ redirect off
        source_ remove other
    fi
    cat "$d/after.txt"
    grep '"deploy_ok"' "$d/deploy.txt" | grep '"n"' | head -n 1 | cut -c1-400
}

collect() { # journals, access log and timeline of the whole run
    observe "$OUT/final"
    snapshot_events "$OUT/final"
    cp "$W/src/source/access.log" "$OUT/final/source-access.log"
}

case $mode in
main)
    bring_up "$UPD/A"
    for c in c1 c2 c3 c4 c5 c6a c6b c7 c8 c9; do one_case "$c"; done

    say "good release B after the nine cases"
    mkdir -p "$OUT/good"
    "$QUIET" wait
    source_ publish "$UPD/release-B"
    start_call "$OUT/good/start.json"
    cut -c1-600 "$OUT/good/start.json"
    cluster py wait --version 1.2.6 $E --timeout 300 | tee "$OUT/good/wait.json"
    sleep 10
    deploy_once "$OUT/good/deploy.txt"
    cluster py status >"$OUT/good/status.json" 2>&1
    observe "$OUT/good/after"
    snapshot_events "$OUT/good"
    cp "$W/src/source/access.log" "$OUT/good/source-access.log"
    cat "$OUT/good/after.txt"

    say "nca --help of every command"
    cluster mx m1 bash -s <"$HERE/help_walk.sh" >"$OUT/cli-help.txt" 2>&1
    say "public names of the SDK"
    docker run --rm --name "$FIX_PREFIX-names" --network none -v "$ROOT/sdk/python:/sdk:ro" -v "$HERE:/mine:ro" \
        -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 \
        python:3.11-slim-bookworm python -u /mine/sdk_names.py >"$OUT/sdk-names.txt" 2>&1
    collect
    ;;
control)
    bring_up "$3"
    one_case c1
    cluster py wait --version 1.2.6 $E --timeout 180 | tee "$OUT/c1/wait.json"
    sleep 10
    deploy_once "$OUT/c1/deploy.txt"
    cluster py status >"$OUT/c1/status.json" 2>&1
    observe "$OUT/c1/after"
    snapshot_events "$OUT/c1"
    cp "$W/src/source/access.log" "$OUT/c1/source-access.log"
    cat "$OUT/c1/after.txt"
    collect
    ;;
*)
    echo "usage: run.sh main OUT | control OUT BINARY" >&2
    exit 2
    ;;
esac
cluster load stop >"$OUT/load-stop.txt" 2>&1
say "down"
cluster down
say "done"
