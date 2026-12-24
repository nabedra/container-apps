#!/usr/bin/env bash
# SEC-012 live run. Usage: run.sh setup|move|build-bomb|trial|full|mutant|inspect   (cluster up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE. The machine containers must already carry the outer caps:
#   docker update --cpus 3 --memory 3g --memory-swap 3g --pids-limit 9000 <each machine container>
# setup   label the leader's machine, deploy the witness apps and the two jobs, run them, list every container's limit
# trial   the bomb for 20 s (sampler only), then remove it
# full    the bomb for 300 s with the sampler, a scale 1 -> 2 redeploy at 60 s, then remove it
# mutant  the same as full, on a cluster running a daemon without the limit; the bomb is cut at 6,000 processes
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec012} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LIVE=$HOME/nca123/bin/live
OUT=${OUT:-$HERE/out}
mkdir -p "$OUT"
MACHINE=${MACHINE:-m1}; OTHER=${OTHER:-m2}; CM=${CM:-m2}   # the bomb machine (the leader), a second controller, the machine the client talks to
client() { "$LIVE" client $CM python3 - "$@" <"$HERE/client.py"; }
leader() { "$LIVE" cli $OTHER cluster status | python3 -c 'import json,sys; print(json.load(sys.stdin)["leader_id"])'; }
case ${1:-} in
setup)
    L=$(leader); echo "leader $L" | tee "$OUT/leader.txt"
    [ "$L" = 0000000000000001 ] || { echo "leader is not m1: adapt --machine"; exit 1; }
    client prep "$L" 2>&1 | tee "$OUT/setup.log"
    client runjobs 2>&1 | tee -a "$OUT/setup.log"
    python3 "$HERE/containers.py" | tee "$OUT/containers.jsonl"
    ;;
build-bomb)
    W=$HOME/nca123/live-$LIVE_PREFIX/bomb-build; rm -rf "$W"; mkdir -p "$W"
    gcc -O2 -static -o "$W/bomb" "$HERE/bomb.c" && printf 'FROM busybox:stable\nCOPY bomb /bomb\nCMD ["/bomb"]\n' >"$W/Dockerfile"
    docker build -q -t "$(docker port "$LIVE_PREFIX-registry" 5000/tcp)/live/bomb:1" "$W" && \
        docker push "$(docker port "$LIVE_PREFIX-registry" 5000/tcp)/live/bomb:1" | tail -1
    ;;
move)
    # make the current leader the bomb machine: move the label and the witness apps there
    L=$(leader); echo "leader $L" | tee "$OUT/leader.txt"
    client move "$L" 2>&1 | tee -a "$OUT/setup.log"
    ;;
inspect)
    python3 "$HERE/containers.py"
    ;;
trial|full|mutant)
    mode=$1; secs=${SECS:-300}; [ "$mode" = trial ] && secs=20
    # The control runs without the safety cut: its bomb is bounded by the outer cap alone, on a throwaway runner.
    safety=(); [ "$mode" = mutant ] && safety=(--stop-at 0 --max-load 100000)
    D=$OUT/$mode; rm -rf "$D"; mkdir -p "$D"
    # The precondition of the run: the bomb's machine is the leader right before the bomb starts. If not, this is not a run.
    L=$("$LIVE" cli $OTHER cluster status | python3 -c 'import json,sys; print(json.load(sys.stdin)["leader_id"])')
    if [ "$L" != "$(printf '%016d' "${MACHINE#m}")" ]; then echo "NOT A RUN: leader is $L, the bomb machine is $MACHINE"; rm -rf "$D"; exit 6; fi
    SINCE=$(date -u '+%Y-%m-%d %H:%M:%S'); echo "$SINCE" >"$D/since-utc.txt"
    { uptime; docker ps --format '{{.Names}}' | sed -E 's/^(nca-bl-[a-z0-9]+).*/\1/' | sort | uniq -c; } >"$D/host-before.txt"
    "$LIVE" cli $OTHER cluster status >"$D/cluster-before.json"
    # A manual run and an event run are alive during the bomb, so every kind of container is in the list taken during it.
    client runjobs >"$D/jobs.log" 2>&1
    L2=$("$LIVE" cli $OTHER cluster status | python3 -c 'import json,sys; print(json.load(sys.stdin)["leader_id"])')
    if [ "$L2" != "$L" ]; then echo "NOT A RUN: leader moved to $L2 before the bomb started"; rm -rf "$D"; exit 6; fi
    # The sampler starts first and waits for the bomb's container, so the climb to the limit is seen from the first process.
    python3 "$HERE/sampler.py" --out "$D" --seconds $secs --machine $MACHINE --other $OTHER "${safety[@]}" >"$D/sampler.log" 2>&1 &
    SP=$!
    # The control may take its runner down: its samples and election lines go to the run's log as they are made.
    if [ "$mode" = mutant ]; then
        tail -n +1 -F "$D/samples.jsonl" 2>/dev/null &
        TAIL=$!
        for m in m1 m2 m3 m4; do
            docker exec "$LIVE_PREFIX-$m" journalctl -u nca -f -n 0 -o short-iso 2>&1 |
                grep --line-buffered -E 'election|became leader|leader term ended|suspect|no quorum' | sed -u "s/^/J-$m /" | cut -c1-200 &
        done
    fi
    client bomb >"$D/bomb.log" 2>&1; cat "$D/bomb.log"
    if [ "$mode" != trial ]; then
        for _ in $(seq 40); do kill -0 $SP 2>/dev/null || break; sleep 1; done
        python3 "$HERE/containers.py" >"$D/containers-during.jsonl"
        for _ in $(seq 5); do kill -0 $SP 2>/dev/null || break; sleep 1; done
        kill -0 $SP 2>/dev/null && client grow >"$D/grow.log" 2>&1; cat "$D/grow.log"
    fi
    wait $SP; echo "sampler exit $?" | tee -a "$D/sampler.log"
    { uptime; docker ps --format '{{.Names}}' | sed -E 's/^(nca-bl-[a-z0-9]+).*/\1/' | sort | uniq -c; } >"$D/host-after.txt"
    "$LIVE" cli $OTHER cluster status >"$D/cluster-after.json"
    # A machine at the outer cap cannot run journalctl: the control removes its bomb before the journals are read.
    [ "$mode" = mutant ] && { kill "$TAIL"; pkill -f 'journalctl -u nca -f'; client remove-bomb 2>&1 | tee -a "$D/bomb.log"; sleep 10; }
    "$LIVE" cli $OTHER events --types 'machine.*' --limit 500 >"$D/events-machine.json"
    python3 "$HERE/containers.py" >"$D/containers-after.jsonl"
    # The daemon journals of all machines for the whole run, whole and the election lines alone.
    for m in m1 m2 m3 m4; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u nca --since "$SINCE" --no-pager -o short-iso >"$D/journal-$m.log" 2>&1
        grep -E 'election|became leader|leader term ended|becomes (leader|candidate|follower)|vote is changing|Elapsed|Unreachable|no quorum|suspect' "$D/journal-$m.log" | cut -c1-260 >"$D/elections-$m.log"
        gzip -f "$D/journal-$m.log"
    done
    [ "$mode" = mutant ] || client remove-bomb 2>&1 | tee -a "$D/bomb.log"
    sleep 5; docker exec "$LIVE_PREFIX-$MACHINE" docker ps -a --format '{{.Names}} {{.Status}}' >"$D/m1-containers-end.txt"
    cat "$D/m1-containers-end.txt"
    ;;
*) echo "usage: run.sh setup|move|build-bomb|trial|full|mutant|inspect" >&2; exit 2 ;;
esac
