#!/usr/bin/env bash
# One scenario of VUPD-005 on a fresh cluster of 3 controllers and 1 worker.
#
#   run.sh a|b|c|d|e|f|control
#
# The final round, on F. Needs ~/nca127/rel/updF (A, A-faults, release-A, release-B, REF) and, for
# the control, the build of build.sh in ~/nca127/rel/f-u5. Raw results go to
# <clone>/.run/results/<scenario>/. It records;
# analyze.py reads the records. After the kill it makes only read calls.
set -uo pipefail
export FIX_PREFIX=${FIX_PREFIX:-nca-u5} FIX_SUBNET=${FIX_SUBNET:-172.31.205}
sc=${1:?scenario a|b|c|d|e|f|control}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
S=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
W=$HOME/nca127/live-$FIX_PREFIX
UPD=$HOME/nca127/rel/updF
export FIX_UPD=$UPD
MINE=$HOME/nca127/rel/f-u5
R=$ROOT/.run/results/$sc
E=()
for i in 1 2 3; do E+=(--endpoint "https://$FIX_SUBNET.1$i:7400"); done

case $sc in
a | d | e | f) BINARY=$UPD/A ;;
b | c) BINARY=$UPD/A-faults ;;
control) BINARY=$MINE/A-inplace ;;
*) echo "unknown scenario $sc" >&2; exit 2 ;;
esac

[ ! -e "$R" ] || mv "$R" "$R.earlier-$(date +%s)"
mkdir -p "$R"
exec > >(tee "$R/run.log") 2>&1
say() { printf '%s %s\n' "$(date +%H:%M:%S.%3N)" "$*"; }
dx() { local m=$1; shift; timeout 420 docker exec -i "$FIX_PREFIX-$m" "$@" </dev/null; }
im() { local m=$1; shift; dx "$m" bash /root/in_machine.sh "$@"; }
fx() { bash "$S/cluster.sh" "$@"; }

free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
[ "$free" -ge 35 ] || { say "only ${free} GB free on C:, not starting"; exit 1; }
[ -x "$BINARY" ] || { say "no binary at $BINARY"; exit 1; }
{
    echo "scenario=$sc"
    echo "cluster_binary=$BINARY"
    echo "cluster_binary_sha=$(sha256sum "$BINARY" | cut -d' ' -f1)"
    echo "plain_a_sha=$(sha256sum "$UPD/A" | cut -d' ' -f1)"
    echo "b_sha=$(sha256sum "$UPD/release-B/nca-linux-amd64" | cut -d' ' -f1)"
    echo "b_size=$(stat -c %s "$UPD/release-B/nca-linux-amd64")"
    echo "product_ref=$(cat "$UPD/REF")"
    echo "commit=$(git -C "$ROOT" rev-parse HEAD)"
} >"$R/meta.txt"
cat "$R/meta.txt"

"$HOME/nca127/bin/quiet" wait
say "up: $(uptime)"
if ! fx up --binary "$BINARY" --controllers 3 --workers 1 --ingress m4 --manual >"$R/up.log" 2>&1; then
    tail -20 "$R/up.log"
    say "the cluster did not come up"
    exit 1
fi
fx endpoints >"$R/endpoints.tsv"
cat "$R/endpoints.tsv"
fx py setup-app --app web --replicas 2 >"$R/setup-app.txt" 2>&1
cat "$R/setup-app.txt"
leader=$(awk -F'\t' '$4 == "leader" {print $1}' "$R/endpoints.tsv")
mover=$(awk -F'\t' '$3 == "controller" && $4 != "leader" {print $2 "\t" $1}' "$R/endpoints.tsv" | sort | head -n 1 | cut -f2)
say "leader $leader, first to move $mover"
printf 'leader=%s\nmover=%s\n' "$leader" "$mover" >>"$R/meta.txt"
for m in m1 m2 m3 m4; do
    docker cp "$HERE/../in_machine.sh" "$FIX_PREFIX-$m:/root/in_machine.sh"
    docker exec -d "$FIX_PREFIX-$m" bash -c 'bash /root/in_machine.sh sampler >>/root/installed.log 2>&1'
done

# Final round, records only: pods, their CPU cap and throttling before the update, and the load.
bash "$S/observe.sh" "$R/before" --since "$(($(date +%s) - 600))" --app web >"$R/observe-before.txt" 2>&1
grep '^pod ' "$R/observe-before.txt"
while :; do echo "$(date +%s.%3N) $(cut -d' ' -f1-3 /proc/loadavg)"; sleep 5; done >"$R/load.txt" 2>&1 &
load_sampler=$!
trap 'kill "$load_sampler" 2>/dev/null' EXIT

# The load bound of a timed part: the 2 minutes and the 10 minutes of the record.
waited=0
while [ "$(awk '{print ($1 < 8) ? 1 : 0}' /proc/loadavg)" != 1 ] && [ $waited -lt 1800 ]; do
    sleep 30
    waited=$((waited + 30))
done
say "load wait ${waited}s; $(uptime)"
echo "uptime_start=$(uptime) (waited ${waited}s for load)" >>"$R/meta.txt"

T0=$(date +%s)
echo "t0=$T0" >>"$R/meta.txt"
fx load start route requests --url "http://$FIX_SUBNET.14/" --host web.test --rate 10
fx load start timeline timeline "${E[@]}"
sleep 10
bash "$S/source.sh" rate 2000000
bash "$S/source.sh" publish "$UPD/release-B"

watcher=
case $sc in
a | control)
    im "$mover" kill-download >"$R/kill.txt" 2>&1 &
    watcher=$!
    ;;
b | c)
    point=before-swap
    [ $sc = b ] || point=before-restart
    dx "$mover" sh -c "mkdir -p /var/lib/nca/update && touch /var/lib/nca/update/pause-$point"
    im "$mover" kill-paused "$point" >"$R/kill.txt" 2>&1 &
    watcher=$!
    ;;
d)
    im "$mover" kill-first-start >"$R/kill.txt" 2>&1 &
    watcher=$!
    ;;
esac
sleep 2

say "start: $(uptime)"
START=$(date +%s.%3N)
echo "start=$START" >>"$R/meta.txt"
fx py start >"$R/start.json" 2>&1
cat "$R/start.json" | head -c 600
echo

case $sc in
e)
    im "$mover" wait-download >"$R/kill.txt" 2>&1
    cat "$R/kill.txt"
    docker kill "$FIX_PREFIX-$mover" >/dev/null
    KILL=$(date +%s.%3N)
    echo "kill_t=$KILL" >>"$R/kill.txt"
    say "docker kill $mover"
    t=$(mktemp -d)
    docker cp "$FIX_PREFIX-$mover:/usr/local/bin/nca" "$t/nca"
    docker cp "$FIX_PREFIX-$mover:/usr/local/bin/.nca.new" "$t/new"
    {
        echo "stopped_running=$(docker inspect -f '{{.State.Running}}' "$FIX_PREFIX-$mover")"
        echo "stopped_installed_sha=$(sha256sum "$t/nca" | cut -d' ' -f1)"
        echo "stopped_new_size=$(stat -c %s "$t/new")"
        echo "stopped_new_sha=$(sha256sum "$t/new" | cut -d' ' -f1)"
    } >>"$R/kill.txt"
    rm -rf "$t"
    sleep "$(awk -v k="$KILL" -v n="$(date +%s.%3N)" 'BEGIN { s = k + 30 - n; print (s > 0) ? s : 0 }')"
    docker start "$FIX_PREFIX-$mover" >/dev/null
    echo "docker_start_t=$(date +%s.%3N)" >>"$R/kill.txt"
    say "docker start $mover"
    for _ in $(seq 120); do
        dx "$mover" systemctl show nca -P MainPID >/dev/null 2>&1 && break
        sleep 0.5
    done
    docker exec -d "$FIX_PREFIX-$mover" bash -c 'bash /root/in_machine.sh sampler >>/root/installed.log 2>&1'
    im "$mover" back 0 90 >>"$R/kill.txt" 2>&1
    ;;
f)
    im "$mover" wait-download >"$R/wait-download.txt" 2>&1
    cat "$R/wait-download.txt"
    lid=$(dx "$mover" nca --json cluster status | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["leader_id"])')
    leader=$(awk -F'\t' -v id="$lid" '$2 == id {print $1}' "$R/endpoints.tsv")
    say "leader now $leader; kill -9 of its daemon"
    echo "killed_leader=$leader" >>"$R/meta.txt"
    im "$leader" kill-now >"$R/kill.txt" 2>&1
    im "$mover" snap mover_after_leader_kill >>"$R/kill.txt" 2>&1
    ;;
*)
    wait "$watcher"
    ;;
esac
say "kill record:"
cat "$R/kill.txt"

if [ $sc = control ]; then
    # The record's bound for a killed machine is 2 minutes; look for 150 s, then stop.
    sleep 150
    im "$mover" snap control_end >>"$R/kill.txt" 2>&1
    fx py status --endpoint "https://$FIX_SUBNET.11:7400" >"$R/control-status.json" 2>&1
    echo "wait_result=not-waited (control)" >>"$R/meta.txt"
else
    left=$(awk -v s="$START" -v n="$(date +%s.%3N)" 'BEGIN { printf "%d", s + 620 - n }')
    fx py wait --version 1.2.6 --timeout "$left" "${E[@]}" >"$R/wait.json" 2>&1
    echo "wait_rc=$?" >>"$R/meta.txt"
    cat "$R/wait.json"
    sleep 15
fi
say "end: $(uptime)"
echo "uptime_end=$(uptime)" >>"$R/meta.txt"

fx load stop route timeline >"$R/load-stop.txt" 2>&1
cat "$R/load-stop.txt" | head -60
# The whole event log, read once from the start by a new watch.
fx load start events timeline "${E[@]}" >/dev/null 2>&1
sleep 12
fx load stop events >/dev/null 2>&1
bash "$S/observe.sh" "$R/after" --since "$T0" --app web | tee "$R/observe-after.txt"
kill "$load_sampler" 2>/dev/null
for m in m1 m2 m3 m4; do
    im "$m" snap final >"$R/final-$m.txt" 2>&1
    dx "$m" cat /root/installed.log >"$R/installed-$m.log" 2>&1
done
cp "$W/out/route.jsonl" "$W/out/route.jsonl.summary.json" "$W/out/timeline.jsonl" \
    "$W/out/timeline.jsonl.summary.json" "$W/out/events.jsonl" "$R/"
cp "$W/src/source/access.log" "$R/source-access.log"
fx down
say "done: $(uptime)"
