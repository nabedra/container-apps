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
    mode=$1; secs=300; [ "$mode" = trial ] && secs=20
    D=$OUT/$mode; rm -rf "$D"; mkdir -p "$D"
    { uptime; docker ps --format '{{.Names}}' | sed -E 's/^(nca-bl-[a-z0-9]+).*/\1/' | sort | uniq -c; } >"$D/host-before.txt"
    "$LIVE" cli $OTHER cluster status >"$D/cluster-before.json"
    # The sampler starts first and waits for the bomb's container, so the climb to the limit is seen from the first process.
    python3 "$HERE/sampler.py" --out "$D" --seconds $secs --machine $MACHINE --other $OTHER >"$D/sampler.log" 2>&1 &
    SP=$!
    client bomb >"$D/bomb.log" 2>&1; cat "$D/bomb.log"
    if [ "$mode" != trial ]; then
        for _ in $(seq 45); do kill -0 $SP 2>/dev/null || break; sleep 1; done
        kill -0 $SP 2>/dev/null && client grow >"$D/grow.log" 2>&1; cat "$D/grow.log"
    fi
    wait $SP; echo "sampler exit $?" | tee -a "$D/sampler.log"
    { uptime; docker ps --format '{{.Names}}' | sed -E 's/^(nca-bl-[a-z0-9]+).*/\1/' | sort | uniq -c; } >"$D/host-after.txt"
    "$LIVE" cli $OTHER cluster status >"$D/cluster-after.json"
    "$LIVE" cli $OTHER events --types 'machine.*' --limit 500 >"$D/events-machine.json"
    python3 "$HERE/containers.py" >"$D/containers-after.jsonl"
    client remove-bomb 2>&1 | tee -a "$D/bomb.log"
    sleep 5; docker exec "$LIVE_PREFIX-$MACHINE" docker ps -a --format '{{.Names}} {{.Status}}' >"$D/m1-containers-end.txt"
    cat "$D/m1-containers-end.txt"
    ;;
*) echo "usage: run.sh setup|move|build-bomb|trial|full|mutant|inspect" >&2; exit 2 ;;
esac
