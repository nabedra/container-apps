#!/usr/bin/env bash
# VUPD-004, live: a machine whose new version does not start goes back to the old one.
# Copy of ../run.sh for F (release/1.2.5 at 982a4fc9); EXPECTED.md beside this lists the changes.
#
#   run.sh releases            sign the failing releases B1 (exits) and B2 (hangs), as 1.2.6
#   run.sh 1 2 3 4             the four scenarios, each on a fresh cluster
#   run.sh control             scenario 1 on release A without the guard (build: see below)
#
# The control binary: releases.sh build ~/nca127/rel/f-u4/A-noguard A <this dir>/../noguard.patch
# Outputs go to $RESULTS/<name> (default <clone>/.run/results). It records; analyze.py reads.
# EXPECTED.md beside this script fixes what is expected. Run from a file with `bash -l`.
set -uo pipefail
export FIX_PREFIX=nca-u4 FIX_SUBNET=172.31.204
H=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$H/../../../../../../.." && pwd)
S=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
W=$HOME/nca127/live-$FIX_PREFIX
UPD=$HOME/nca127/rel/updF
R=$HOME/nca127/rel/f-u4
RESULTS=${RESULTS:-$ROOT/.run/results}
MACHINES="m1 m2 m3 m4 m5"
C() { bash "$S/cluster.sh" "$@"; }
ep() { echo "https://$FIX_SUBNET.$((10 + ${1#m})):7400"; }

mark() { printf '%s %s (load %s)\n' "$(date +%s.%3N)" "$*" "$(cut -d' ' -f1-3 /proc/loadavg)" | tee -a "$K/marks.txt"; }
setv() { printf '%s=%s\n' "$1" "$2" >>"$K/vars"; }
abort() { echo "ABORT: $*" | tee -a "$K/marks.txt"; samplers_stop; load_stop; exit 1; }

check_disk() {
    local free i
    for i in $(seq 7); do
        free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
        [ "$free" -ge 35 ] && { mark "C: ${free} GB free"; return 0; }
        [ "$i" = 7 ] || { mark "C: only ${free} GB free, waiting 5 minutes"; sleep 300; }
    done
    abort "only ${free} GB free on C:"
}

# Start a cluster only while fewer than 8 are up (FINAL.md, "Laptop, the others").
wait_clusters() {
    local i n
    for i in $(seq 30); do
        n=$("$HOME/nca127/bin/clusters")
        [ "$n" -lt 8 ] && { mark "clusters up before mine: $n"; return 0; }
        sleep 60
    done
    mark "still $n clusters after 30 minutes; going on"
}

# Every 5 s, beside the client counts: load, compile processes, other containers. Records only.
LOADPID=
load_start() {
    while :; do
        printf '%s load %s compile %s clusters %s\n' "$(date +%s.%3N)" "$(cut -d' ' -f1-3 /proc/loadavg)" \
            "$(pgrep -c -x 'cargo|rustc' || true)" "$("$HOME/nca127/bin/clusters")"
        sleep 5
    done >"$K/load.log" 2>&1 &
    LOADPID=$!
}
load_stop() {
    [ -z "$LOADPID" ] || kill "$LOADPID" 2>/dev/null
    LOADPID=
}

wait_load() {
    local i l
    for i in $(seq 60); do
        l=$(cut -d' ' -f1 /proc/loadavg)
        awk -v l="$l" 'BEGIN { exit !(l < 8) }' && return 0
        sleep 30
    done
    mark "load still 8 or more after 30 minutes; going on"
}

releases() {
    mkdir -p "$R"
    printf '#!/bin/sh\nexit 1\n' >"$R/dies"
    printf '#!/bin/sh\nexec sleep infinity\n' >"$R/hangs"
    bash "$S/releases.sh" sign "$R/dies" 1.2.6 "$R/b1" --updates-from 1.2.5
    bash "$S/releases.sh" sign "$R/hangs" 1.2.6 "$R/b2" --updates-from 1.2.5
    sha256sum "$R/dies" "$R/hangs"
}

# inode, mtime, size, SHA-256 and version of the installed binary; unit's pid and start.
facts() {
    local m
    for m in $MACHINES; do
        printf '%s ' "$m"
        C mx "$m" sh -c 'printf "%s %s pid=%s state=%s version=%s\n" "$(stat -c "inode=%i mtime=%Y size=%s" /usr/local/bin/nca)" \
            "sha256=$(sha256sum /usr/local/bin/nca | cut -c1-64)" "$(systemctl show nca -P MainPID)" \
            "$(systemctl show nca -P ActiveState)" "$(timeout 5 /usr/local/bin/nca version 2>&1 | tr " \n" "__")"' </dev/null
    done >"$K/facts.$1"
}

SAMPLERS=()
samplers_start() {
    local m ps
    for m in $MACHINES; do
        ps=0
        [ "$m" != "$1" ] || ps=1
        docker exec "$FIX_PREFIX-$m" bash -c '
            n=0
            while :; do
                t=$(date +%s.%3N)
                echo "S $t $(stat -c "%i %Y %s" /usr/local/bin/nca) $(systemctl show nca -p MainPID -p ActiveState | tr "\n" " ")files=$(ls -A /var/lib/nca/update 2>/dev/null | tr "\n" ",") beside=$(ls -A /usr/local/bin | grep "^\.nca" | tr "\n" ",")"
                if [ "$0" = 1 ] && [ $((n % 5)) = 0 ]; then
                    docker ps -a --format "C $t {{.ID}} {{.Label \"nca.alloc\"}} {{.State}} {{.Status}}"
                fi
                n=$((n + 1))
                sleep 1
            done' "$ps" >"$K/$m.sample.log" 2>&1 &
        SAMPLERS+=($!)
    done
}
samplers_stop() {
    [ ${#SAMPLERS[@]} = 0 ] || kill "${SAMPLERS[@]}" 2>/dev/null
    SAMPLERS=()
}

snap() {
    C cli m1 update status >"$K/status.$1.json" 2>&1
    C cli m1 machines >"$K/machines.$1.json" 2>&1
    C py pods --app web >"$K/pods.$1.jsonl" 2>&1
    local m
    for m in $MACHINES; do
        C mx "$m" docker ps -a --format "$m {{.ID}} {{.Label \"nca.alloc\"}} {{.State}} {{.CreatedAt}}" </dev/null
    done >"$K/containers.$1" 2>&1
}

# until T0 SECONDS: sleep until SECONDS after T0.
until_after() {
    local left
    left=$(awk -v t="$1" -v s="$2" -v n="$(date +%s.%3N)" 'BEGIN { d = t + s - n; print (d > 0 ? d : 0) }')
    sleep "$left"
}

# bring_up NAME FAILING_KIND [cluster.sh up args...]
bring_up() {
    local name=$1 kind=$2
    shift 2
    K=$RESULTS/$name
    rm -rf "$K"
    mkdir -p "$K"
    check_disk
    "$HOME/nca127/bin/quiet" wait
    wait_clusters
    mark "up"
    uptime >>"$K/marks.txt"
    docker ps --format '{{.Names}}' | tr '\n' ' ' >>"$K/marks.txt"
    echo >>"$K/marks.txt"
    C down >>"$K/up.log" 2>&1
    C up --manual "$@" >"$K/up.log" 2>&1 || { tail -30 "$K/up.log"; abort "cluster did not come up"; }
    cp "$W/machines.tsv" "$K/"
    sha256sum "$W/nca" >>"$K/marks.txt"
    LEADER=$(awk -F'\t' '$4 == "leader" { print $1 }' "$K/machines.tsv")
    mapfile -t FOLLOWERS < <(awk -F'\t' '$3 == "controller" && $4 != "leader"' "$K/machines.tsv" | sort -k2,2 | cut -f1)
    WORKER=$(awk -F'\t' '$3 == "worker"' "$K/machines.tsv" | sort -k2,2 | head -n 1 | cut -f1)
    case $kind in
    first) FAIL=${FOLLOWERS[0]} ;;
    second) FAIL=${FOLLOWERS[1]} ;;
    worker) FAIL=$WORKER ;;
    esac
    FAIL_ID=$(awk -F'\t' -v m="$FAIL" '$1 == m { print $2 }' "$K/machines.tsv")
    setv leader "$LEADER"
    setv followers "${FOLLOWERS[*]}"
    setv fail "$FAIL"
    setv fail_id "$FAIL_ID"
    [ "$LEADER" != "$FAIL" ] && [ "$FAIL" != m1 ] || abort "the failing machine would be the leader or m1"
    mark "leader $LEADER, followers ${FOLLOWERS[*]}, failing $FAIL ($FAIL_ID)"
    C py setup-app --app web --replicas 4 >"$K/setup-app.log" 2>&1 || abort "setup-app failed"
}

clients_start() {
    local addr
    C py pods --app web >"$K/pods.setup.jsonl"
    addr=$(python3 -I - "$K/pods.setup.jsonl" "$K/machines.tsv" "$FAIL_ID" <<'PY'
import json, sys
pods = [json.loads(l) for l in open(sys.argv[1]) if l.startswith("{") and '"pod"' in l]
ids = {l.split("\t")[1]: l.split("\t")[0] for l in open(sys.argv[2])}
ok = [p for p in pods if p["machine_id"] != sys.argv[3] and p["ready"] and p["addresses"]]
ok.sort(key=lambda p: (ids.get(p["machine_id"]) == "m1", p["slot"]))
p = ok[0]
a = p["addresses"][0].split("/")[0]
if ":" not in a:
    a += ":8080"
print(a, p["pod"], ids.get(p["machine_id"]))
PY
    ) || abort "no pod for the pod-address client"
    setv pod_target "\"$addr\""
    mark "pod-address client target: $addr"
    load_start
    E=(--endpoint "$(ep "$LEADER")" --endpoint "$(ep "${FOLLOWERS[0]}")" --endpoint "$(ep "${FOLLOWERS[1]}")")
    C load start timeline timeline "${E[@]}"
    C load start mev timeline "${E[@]}" --events 'machine.*' --interval 5
    C load start route requests --url "http://$FIX_SUBNET.11/" --host web.test
    C load start pod --netns m1 requests --url "http://${addr%% *}/"
    C load start deploy deploy --endpoint "$(ep "$LEADER")"
    mark "clients started; deploy endpoint $(ep "$LEADER") ($LEADER)"
}

start_update() {
    wait_load
    uptime >>"$K/marks.txt"
    T0=$(date +%s.%3N)
    setv t0 "$T0"
    mark "start"
    C py start --endpoint "$(ep "$LEADER")" >"$K/start.json" 2>&1
    cat "$K/start.json" | head -c 600
    echo
}

finish() {
    facts after
    snap after
    bash "$S/observe.sh" "$K/after" --since "${SINCE}" --app web >"$K/observe.after.log" 2>&1
    samplers_stop
    C load stop >"$K/load-stop.log" 2>&1
    load_stop
    cp "$W"/out/*.jsonl "$W"/out/*.summary.json "$K/"
    cp "$W/src/source/access.log" "$K/source-access.log"
    mark "end"
    uptime >>"$K/marks.txt"
    C down >"$K/down.log" 2>&1
    tail -1 "$K/down.log"
}

# scenario NAME KIND RELEASE-DIR FAULT [up args...]
scenario() {
    local name=$1 kind=$2 release=$3 fault=$4
    shift 4
    bring_up "$name" "$kind" "$@"
    clients_start
    sleep 45
    SINCE=$(($(date +%s) - 120))
    facts before
    snap before
    bash "$S/observe.sh" "$K/before" --since "$SINCE" --app web >"$K/observe.before.log" 2>&1
    samplers_start "$FAIL"
    case $fault in
    block)
        C block-source "$FAIL" || abort "block-source"
        C mx "$FAIL" nft list table inet fix_block_source </dev/null >"$K/fault.log"
        ;;
    readonly)
        C mx "$FAIL" sh -c 'mount --bind /usr/local/bin /usr/local/bin && mount -o remount,bind,ro /usr/local/bin' </dev/null || abort "mount"
        C mx "$FAIL" sh -c 'touch /usr/local/bin/probe; echo "touch exit $?"; grep " /usr/local/bin " /proc/$(systemctl show nca -P MainPID)/mounts' </dev/null >"$K/fault.log" 2>&1
        grep -q 'Read-only file system' "$K/fault.log" && grep -q ' ro,' "$K/fault.log" || abort "the directory is not read-only"
        ;;
    esac
    bash "$S/source.sh" publish "$release"
    start_update
}

stopped_wait() {
    C py wait --version 1.2.6 --timeout "$1" --endpoint "$(ep "$LEADER")" --endpoint "$(ep "${FOLLOWERS[1]}")" >"$K/wait.$2.json" 2>&1
    echo "wait exit $?" | tee -a "$K/wait.$2.json"
    cat "$K/wait.$2.json"
    mark "wait $2 done"
}

one_two() { # NAME RELEASE [up args]
    local name=$1 release=$2
    shift 2
    scenario "$name" first "$release" none "$@"
    stopped_wait 400 first
    snap stop
    until_after "$T0" 100
    snap t100
    until_after "$T0" 245
    mark "observation at $(awk -v n="$(date +%s.%3N)" -v t="$T0" 'BEGIN { printf "%.1f", n - t }') s after start"
    finish
}

s1() { one_two s1 "$R/b1"; }
s2() { one_two s2 "$R/b2"; }

s3() {
    scenario s3 second "$UPD/release-B" block
    stopped_wait 400 first
    local stopped
    stopped=$(date +%s.%3N)
    setv stopped_seen "$stopped"
    snap stop
    facts stop
    until_after "$stopped" 310
    snap both
    facts both
    C unblock-source "$FAIL" || abort "unblock-source"
    mark "rule removed"
    wait_load
    setv t1 "$(date +%s.%3N)"
    C py start --endpoint "$(ep "$LEADER")" >"$K/start2.json" 2>&1
    mark "second start"
    stopped_wait 600 second
    sleep 30
    finish
}

s4() {
    scenario s4 worker "$UPD/release-B" readonly
    stopped_wait 400 first
    snap stop
    until_after "$T0" 245
    finish
}

control() {
    [ -x "$R/A-noguard" ] || { echo "build $R/A-noguard first"; exit 1; }
    scenario control first "$R/b1" none --binary "$R/A-noguard"
    until_after "$T0" 100
    snap t100
    until_after "$T0" 250
    mark "observation at $(awk -v n="$(date +%s.%3N)" -v t="$T0" 'BEGIN { printf "%.1f", n - t }') s after start"
    C mx "$FAIL" sh -c 'systemctl show nca -p ActiveState -p SubState -p MainPID -p NRestarts -p ExecMainStatus; stat -c "size=%s" /usr/local/bin/nca; cat /usr/local/bin/nca | head -c 100; ls -la /usr/local/bin/.nca* /var/lib/nca/update; systemctl is-active nca-update-guard; ls /etc/systemd/system/nca-update-guard.service' </dev/null >"$K/failing.at-end.log" 2>&1
    finish
}

mkdir -p "$RESULTS"
for what in "$@"; do
    case $what in
    releases) releases ;;
    1) (s1) ;;
    2) (s2) ;;
    3) (s3) ;;
    4) (s4) ;;
    control) (control) ;;
    *) echo "unknown: $what"; exit 2 ;;
    esac
    echo "== $what done"
done
