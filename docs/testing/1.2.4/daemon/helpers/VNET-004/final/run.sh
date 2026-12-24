#!/usr/bin/env bash
# VNET-004 on a GitHub-hosted Ubuntu 26.04 runner, on the commit that ships. EXPECTED.md (beside this file
# and in the directory above) says what is expected; this records it. A copy of ../run.sh; EXPECTED.md here
# lists every change. The files it uses unchanged (search.py, compare.py, *.bt, Dockerfile.tracer) stay above.
#
#   run.sh form OUT     sentences (1), (3), (5) and the control (8a44782f)
#   run.sh update OUT   sentences (4) and (5): the 1.2.4 of 07e780e8 updates itself to 982a4fc9
#
# Through .github/workflows/record.yml:
#   gh workflow run record.yml --ref final/VNET-004 -f record=VNET-004 -f ref=final/VNET-004 \
#     -f command='bash docs/testing/1.2.4/daemon/helpers/VNET-004/final/run.sh form "$RECORD_OUT"'
#
# Everything the run produces goes to a private directory first. search.py looks in it for the private
# keys and only then copies it, with anything secret replaced, to OUT. Only RESULT and CHECK lines and
# the stage names are printed while it runs.
#
# To try the script on a laptop (no evidence): VNET_DRY=1 (AppArmor is not required to be in force),
# VNET_PRODUCT_BIN, VNET_CONTROL_BIN (part form), VNET_UPD (a directory with A, B, release-A,
# release-B; part update), VNET_TEST_KEY (that release key).
set -uo pipefail

PART=${1:?form or update}
mkdir -p "${2:?output directory}"
OUT=$(cd "$2" && pwd)
V_HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
V_ROOT=$(cd "$V_HERE/../../../../../../.." && pwd)
V_BASE=$(cd "$V_HERE/.." && pwd) # the unchanged files of the committed check
V_FIX=$V_ROOT/docs/testing/1.2.4/daemon/helpers/shared
PRODUCT_SHA=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPING_SHA256=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
CONTROL_SHA=8a44782fdefdd3ae5c1513135a786a868c6593c9
BEFORE_SHA=07e780e81902e556e5544b5442ba24c29395e6f9
PREFIX=${VNET_PREFIX:-nca-n4}
SUBNET=${VNET_SUBNET:-172.31.223}
DRY=${VNET_DRY:-}
BASE=$HOME/nca127/live-$PREFIX
PRIV=$BASE/private-$PART
CORPUS=$PRIV/corpus
TRACER=${PREFIX}t-tracer # not "$PREFIX-": the fixtures remove and count that prefix
TRACER_IMAGE=$PREFIX-tracer
IMAGE=$SUBNET.29:5000/live/busybox:stable
MS=(m1 m2 m3)

[ "$PART" = form ] || [ "$PART" = update ] || { echo "part is form or update" >&2; exit 2; }
rm -rf "$PRIV"
(umask 077; mkdir -p "$CORPUS" "$PRIV/secrets" "$PRIV/trace" "$BASE/bin")
exec 3>&1
exec >>"$CORPUS/console.log" 2>&1

say() { printf '%s\n' "$*" >&3; printf '%s\n' "$*"; }
stage() { say "[$(date -u +%H:%M:%S) up $(cut -d' ' -f1 /proc/uptime) load $(cut -d' ' -f1 /proc/loadavg)] $*"; }
FAILED=0
# result SENTENCE true|false|not-observed DETAIL
result() {
    say "RESULT sentence $1 observed $2: $3"
    printf '%s\t%s\t%s\n' "$1" "$2" "$3" >>"$CORPUS/results.tsv"
    [ "$2" = true ] || FAILED=1
}
now_up() { cut -d' ' -f1 /proc/uptime; }
ip_of_m() { echo "$SUBNET.$((10 + ${1#m}))"; }
# on mN CMD...: a command on a machine, no stdin.
on() { local m=$1; shift; timeout "${T:-300}" docker exec "$PREFIX-$m" "$@" </dev/null; }
lj() { python3 -I "$V_ROOT/scripts/live/lj.py" "$@"; }

# ── the tracer ──────────────────────────────────────────────────────────────────────────────────

TRACING=
tracer_start() {
    docker build -q -t "$TRACER_IMAGE" -f "$V_BASE/Dockerfile.tracer" "$V_BASE" || return 1
    docker rm -f "$TRACER" >/dev/null 2>&1
    docker run -d --name "$TRACER" --privileged --pid=host -v /sys:/sys -v /lib/modules:/lib/modules:ro \
        -v "$V_BASE:/bt:ro" -v "$PRIV/trace:/t" "$TRACER_IMAGE" sh -c '
        mountpoint -q /sys/kernel/tracing || mount -t tracefs tracefs /sys/kernel/tracing
        umask 077
        export BPFTRACE_PERF_RB_PAGES=16384
        bpftrace /bt/keys.bt >/t/keys.raw 2>/t/keys.err &
        bpftrace /bt/exec.bt >/t/exec.log 2>/t/exec.err &
        wait' >/dev/null || return 1
    local i
    for i in $(seq 90); do
        if docker exec "$TRACER" sh -c 'grep -q READY /t/keys.raw && grep -q READY /t/exec.log' 2>/dev/null; then
            TRACING=1
            stage "tracer attached"
            return 0
        fi
        sleep 1
    done
    docker run --rm -v "$PRIV/trace:/t" "$TRACER_IMAGE" sh -c 'head -40 /t/keys.err /t/exec.err'
    return 1
}
tracer_stop() {
    [ -n "$TRACING" ] || return 0
    TRACING=
    sleep 2
    docker exec "$TRACER" sh -c 'kill -INT $(pidof bpftrace)'
    timeout 60 docker wait "$TRACER" >/dev/null
    docker run --rm -v "$PRIV/trace:/t" "$TRACER_IMAGE" chown -R "$(id -u):$(id -g)" /t
    docker rm -f "$TRACER" >/dev/null
    cp "$PRIV/trace/exec.log" "$CORPUS/process-arguments.log"
    # The tracer's own messages, without the warning bpftrace gives outside the first PID namespace.
    (cd "$PRIV/trace" && grep -H -E 'Lost|ERROR|Attached' keys.err exec.err) >"$CORPUS/tracer-messages.txt"
    { cat "$PRIV/trace/keys.err" "$PRIV/trace/exec.err"; cat "$PRIV/trace/keys.raw"; grep -a '^Lost ' "$PRIV/trace/exec.log"; } |
        grep -a -c '^Lost [0-9]' >"$PRIV/lost"
    say "CHECK tracer: $(grep -c '^X ' "$PRIV/trace/exec.log") programs started were recorded, lost-event lines: $(cat "$PRIV/lost")"
}

# ── host facts, kernel log ──────────────────────────────────────────────────────────────────────

kernel_log() { docker run --rm --privileged "$TRACER_IMAGE" dmesg; }
# mark NAME: a line in the kernel log to read from.
mark() { docker run --rm --privileged "$TRACER_IMAGE" sh -c "echo vnet004-mark-$1 >/dev/kmsg"; }
# denials NAME FILE: the kernel's DENIED lines of the profile wg after that mark.
denials() {
    kernel_log | awk -v s="vnet004-mark-$1" 'index($0, s) { on = 1 } on' |
        grep 'apparmor="DENIED"' | grep 'profile="wg"' >"$2"
    grep -o 'name="[^"]*"' "$2" | sort | uniq -c | tr -s ' ' | tr '\n' ';'
}
host_facts() {
    stage "runner"
    {
        cat /etc/os-release
        uname -r -m
        docker version --format 'docker {{.Server.Version}}'
        uptime
        df -h / /mnt 2>/dev/null
        if [ -z "$DRY" ]; then
            sudo grep '^wg ' /sys/kernel/security/apparmor/profiles
            sudo aa-status | grep -E 'profiles are|^ *wg$'
            cat /etc/apparmor.d/wg
        fi
    } >"$CORPUS/runner.txt" 2>&1
    say "CHECK runner: $(sed -n 's/^PRETTY_NAME=//p' "$CORPUS/runner.txt") kernel $(uname -r), host list: $(grep -m1 '^wg (' "$CORPUS/runner.txt")"
}

# ── builds ──────────────────────────────────────────────────────────────────────────────────────

fetch_ref() { git -C "$V_ROOT" cat-file -e "$1^{commit}" 2>/dev/null || git -C "$V_ROOT" fetch -q --depth=1 origin "$1"; }
# build_ref NAME SHA [PATCH]: release build of that commit into $BASE/bin/NAME.
build_ref() {
    local name=$1 sha=$2 patch=${3:-} wt=$BASE/wt-$1 start=$SECONDS
    fetch_ref "$sha" || return 1
    git -C "$V_ROOT" worktree remove --force "$wt" 2>/dev/null
    git -C "$V_ROOT" worktree add -q --detach "$wt" "$sha" || return 1
    [ -z "$patch" ] || git -C "$wt" apply "$patch" || return 1
    (cd "$wt/daemon" && CARGO_TARGET_DIR="$V_ROOT/daemon/target" cargo build --release --locked) \
        >"$CORPUS/build-$name.log" 2>&1 || { tail -30 "$CORPUS/build-$name.log" >&3; return 1; }
    install -m 755 "$V_ROOT/daemon/target/release/nca" "$BASE/bin/$name"
    say "CHECK build $name of ${sha:0:8}: $((SECONDS - start)) s, $("$BASE/bin/$name" --version), sha256 $(sha256sum "$BASE/bin/$name" | cut -c1-64)"
}

# ── steps both parts use ────────────────────────────────────────────────────────────────────────

machines_listed() { on m1 nca --json machines >"$1" 2>>"$PRIV/nca.err"; }
formed() {
    machines_listed "$CORPUS/machines.json" || return 1
    python3 -I - "$CORPUS/machines.json" <<'PY' || return 1
import json, sys
items = json.load(open(sys.argv[1]))["items"]
sys.exit(len(items) != 3 or any(m["state"] != "active" for m in items))
PY
    [ "$(on m1 nca --json cluster status 2>>"$PRIV/nca.err" | lj len voter_ids)" = 3 ]
}
# until_true SECONDS CMD...
until_true() {
    local end=$((SECONDS + $1))
    shift
    until "$@"; do
        [ "$SECONDS" -lt "$end" ] || return 1
        sleep 2
    done
}

# profile_check WHEN: the kernel's list and a denied/allowed pair of `wg` calls in every machine.
profile_check() {
    local when=$1 m f line good=0
    for m in "${MS[@]}"; do
        f=$CORPUS/profile-$when-$m.txt
        on "$m" sh -c 'mountpoint -q /sys/kernel/security || mount -t securityfs securityfs /sys/kernel/security
            echo "list: $(grep "^wg " /sys/kernel/security/apparmor/profiles)"
            umask 077
            ip link add vnet004p type wireguard
            wg genkey >/root/vnet004-probe.key
            answer=$(wg set vnet004p private-key /root/vnet004-probe.key 2>&1); echo "key file under /root: exit $? $answer"
            cat /root/vnet004-probe.key | wg set vnet004p private-key /dev/stdin; echo "same key through a pipe on /dev/stdin: exit $?"
            ip link del vnet004p; rm -f /root/vnet004-probe.key' >"$f" 2>&1
        line=$(tr '\n' ';' <"$f")
        if grep -qx 'list: wg (enforce)' "$f" && grep -q '^key file under /root: exit [1-9].*Permission denied' "$f" &&
            grep -qx 'same key through a pipe on /dev/stdin: exit 0' "$f"; then
            good=$((good + 1))
        fi
        say "CHECK profile $when $m: $line"
    done
    say "CHECK profile $when: in force in $good of 3 machines"
    [ "$good" = 3 ] || [ -n "$DRY" ]
}

# label_machines: vnet004=mK on machine mK.
label_machines() {
    local m id
    machines_listed "$CORPUS/machines.json" || return 1
    for m in "${MS[@]}"; do
        id=$(lj machine-id "$(ip_of_m "$m"):7400" <"$CORPUS/machines.json") || return 1
        on m1 nca machine label "$id" "vnet004=$m" || return 1
    done
}
# deploy_apps http|echo: p1..p3, pK on mK, each allowed to reach the other two.
deploy_apps() {
    python3 - "$V_ROOT/sdk/python/src" "$IMAGE" "$1" >"$CORPUS/apps.json" <<'PY' || return 1
import json, sys
sys.path.insert(0, sys.argv[1])
from nabedra_container_apps import App
image, mode, resources = sys.argv[2], sys.argv[3], []
for k in (1, 2, 3):
    serve = f"echo m{k} > /tmp/index.html; exec httpd -f -p 8080 -h /tmp" if mode == "http" else "exec nc -lk -p 8080 -e cat"
    app = App(f"p{k}", image=image, port=8080, command=["sh", "-c", serve], requires={"vnet004": f"m{k}"},
              connects_to=[f"p{j}" for j in (1, 2, 3) if j != k], reserved_cpu=0.05, reserved_memory="32Mi",
              max_memory="64Mi", stop_timeout="1s")
    resources.append({"kind": "app", "spec": app.to_dict()})
print(json.dumps({"resources": resources}, indent=1))
PY
    docker cp "$CORPUS/apps.json" "$PREFIX-m1:/root/apps.json" || return 1
    on m1 nca --json deploy -f /root/apps.json >"$CORPUS/deploy.out" 2>&1 || { cat "$CORPUS/deploy.out"; return 1; }
}
apps_ready() {
    local k
    for k in 1 2 3; do
        on m1 nca --json app status "p$k" 2>>"$PRIV/nca.err" | tee "$CORPUS/status-p$k.json" | lj app-ready 1 || return 1
    done
}
declare -A CID ADDR
# find_pods: the container and address of pK on mK, and no pod of pK elsewhere.
find_pods() {
    local k m found
    : >"$CORPUS/pods.txt"
    for k in 1 2 3; do
        for m in "${MS[@]}"; do
            found=$(on "$m" docker ps --filter label=nca.alloc --format '{{.ID}} {{.Label "nca.alloc"}}' |
                awk -v p="^p$k/" '$2 ~ p { print $1 }')
            if [ "$m" = "m$k" ]; then
                [ "$(wc -w <<<"$found")" = 1 ] || return 1
                CID[$k]=$found
                local from="label nca.ip"
                ADDR[$k]=$(on "$m" docker inspect -f '{{index .Config.Labels "nca.ip"}}' "$found" | tr -d ' ')
                if [ -z "${ADDR[$k]}" ] || [ "${ADDR[$k]}" = "<novalue>" ]; then
                    from="Docker's network"
                    ADDR[$k]=$(on "$m" docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$found" | awk '{print $1}')
                fi
                [ -n "${ADDR[$k]}" ] || return 1
                printf 'p%s on %s container %s address %s (from %s; %s)\n' "$k" "$m" "$found" "${ADDR[$k]}" "$from" \
                    "$(on "$m" docker inspect -f 'runtime {{.HostConfig.Runtime}}, network mode {{.HostConfig.NetworkMode}}' "$found")" | tee -a "$CORPUS/pods.txt"
            else
                [ -z "$found" ] || return 1
            fi
        done
    done
}

# forward_drop: the policy a host has when Docker turns forwarding on itself (FINAL-NOTES.md).
forward_drop() {
    local m before
    for m in "${MS[@]}"; do
        before=$(on "$m" iptables -S FORWARD | head -1)
        on "$m" iptables -P FORWARD DROP || return 1
        say "CHECK firewall $m: FORWARD was '$before', now '$(on "$m" iptables -S FORWARD | head -1)'"
    done
}
# rules WHEN: each machine's FORWARD policy printed, its iptables and nftables rules kept.
rules() {
    local when=$1 m
    for m in "${MS[@]}"; do
        on "$m" sh -c 'iptables -S; echo "== nft"; nft list ruleset' >"$CORPUS/rules-$when-$m.txt" 2>&1
        say "CHECK firewall $when $m at $(date -u +%H:%M:%S): $(grep -m1 '^-P FORWARD' "$CORPUS/rules-$when-$m.txt"); DOCKER-USER: $(grep '^-A DOCKER-USER' "$CORPUS/rules-$when-$m.txt" | tr '\n' ';')"
    done
}
# pod_cpu WHEN: each pod's CPU limit and how often the kernel held it back.
pod_cpu() {
    local k
    for k in 1 2 3; do
        say "CHECK pod cpu $1 p$k at $(date -u +%H:%M:%S): $(on "m$k" docker exec "${CID[$k]}" sh -c \
            'echo "cpu.max $(cat /sys/fs/cgroup/cpu.max)"; grep -E "^(nr_periods|nr_throttled|throttled_usec) " /sys/fs/cgroup/cpu.stat' 2>&1 | tr '\n' ' ')"
    done
}

collect() {
    local m
    for m in "${MS[@]}"; do
        docker ps --format '{{.Names}}' | grep -qx "$PREFIX-$m" || continue
        on "$m" journalctl --no-pager -o export >"$CORPUS/journal-$m.export"
        on "$m" journalctl --no-pager -o short-precise -u nca -u nca-update-guard >"$CORPUS/journal-$m.nca.log"
        on "$m" nca --json events >"$CORPUS/events-$m.json" 2>&1
        say "CHECK events $m: exit $?, $(wc -c <"$CORPUS/events-$m.json") bytes"
        on "$m" nca --json events --daemon >"$CORPUS/events-daemon-$m.json" 2>&1
        say "CHECK daemon events $m: exit $?, $(wc -c <"$CORPUS/events-daemon-$m.json") bytes"
        on "$m" sh -c 'for f in /proc/[0-9]*/cmdline; do tr "\0" " " <"$f" 2>/dev/null; echo; done' >"$CORPUS/cmdlines-$m.txt"
        (umask 077; on "$m" cat /var/lib/nca/overlay.key >"$PRIV/secrets/$m.overlay")
    done
    [ -z "${1:-}" ] || cp "$1" "$CORPUS/fixture.log" 2>/dev/null
}
host_logs() {
    kernel_log >"$CORPUS/kernel.log"
    [ -n "$DRY" ] || sudo journalctl --no-pager -o export --since "@$STARTED" >"$CORPUS/runner-journal.export"
}

# The search, then the copy to OUT, then nothing private is left.
publish() {
    host_logs
    stage "searching and publishing"
    python3 -I "$V_BASE/search.py" "$PRIV" "$OUT/$PART" >"$PRIV/search.json"
    mkdir -p "$OUT/$PART"
    cp "$PRIV/search.json" "$OUT/$PART/search.json"
    cat "$PRIV/search.json" >&3
}
judge_secrets() {
    python3 -I - "$PRIV/search.json" "$(cat "$PRIV/lost" 2>/dev/null || echo 1)" <<'PY'
import json, sys
r, lost = json.load(open(sys.argv[1])), int(sys.argv[2])
shown = (r["search_finds_each_key_where_it_is"] and r["overlay_keys_in_capture"] == ["m1", "m2", "m3"]
         and r["probe_keys_captured"] == r["probe_runs_of_wg_set"]
         and r["probe_runs_of_wg_set"] >= 3 and lost == 0)
detail = (f"{r['keys_searched']} keys (overlay of {len(r['overlay_keys'])} machines, {r['probe_keys_captured']} probe keys for "
          f"{r['probe_runs_of_wg_set']} probe runs), {r['files_searched']} files, {r['bytes_searched']} bytes, "
          f"lost tracer events: {lost}, hits: {json.dumps(r['hits']) if r['hits'] else 'none'}")
print(("not-observed" if not shown else "false" if r["hits"] else "true") + "\t" + detail)
PY
}

# ── part form ───────────────────────────────────────────────────────────────────────────────────

form_up() { # BINARY
    stage "three machines, registry"
    (
        export LIVE_PREFIX=$PREFIX LIVE_SUBNET_PREFIX=$SUBNET LIVE_WORK=$BASE/work CLIENT_IMAGE=python:3.11-slim-bookworm
        source "$V_ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh" # sets -euo pipefail
        MACHINES=(m1 m2 m3)
        prepare
    )
    local rc=$?
    [ "$rc" = 0 ] || { say "CHECK machines: prepare exited $rc"; return 1; }
    local m
    for m in "${MS[@]}"; do
        on "$m" sh -c 'mkdir -p /var/log/journal && journalctl --flush'
        docker cp "$1" "$PREFIX-$m:/usr/local/bin/nca" || return 1
    done
}
JOINED=
form_cluster() { # sets JOINED to the exit codes
    local m token rc
    stage "nca setup on m1"
    on m1 nca setup >"$CORPUS/setup-m1.out" 2>&1
    rc=$?
    JOINED="setup m1 exit $rc"
    say "CHECK nca setup on m1: exit $rc"
    [ "$rc" = 0 ] || return 1
    until_true 60 on m1 nca --json cluster status >/dev/null 2>&1
    for m in m2 m3; do
        token=$(on m1 nca --json machine invite --role controller 2>>"$PRIV/nca.err" | lj get value) || return 1
        stage "nca join on $m"
        printf '%s\n' "$token" | timeout 300 docker exec -i "$PREFIX-$m" nca join --peer "$(ip_of_m m1):7400" --token-stdin \
            >"$CORPUS/join-$m.out" 2>&1
        rc=$?
        JOINED="$JOINED, join $m exit $rc"
        say "CHECK nca join on $m: exit $rc"
        [ "$rc" = 0 ] || return 1
    done
    until_true 180 formed || return 1
    say "CHECK cluster: 3 machines active, 3 voters"
}
PAIRS=0
pairs() {
    local k j i answer
    PAIRS=0
    : >"$CORPUS/pairs.txt"
    for k in 1 2 3; do
        for j in 1 2 3; do
            [ "$k" != "$j" ] || continue
            for i in 1 2 3; do
                local began
                began=$(date -u +%H:%M:%S.%3N)
                answer=$(on "m$k" docker exec "${CID[$k]}" wget -q -O - -T 5 "http://${ADDR[$j]}:8080/" 2>&1)
                printf 'p%s -> p%s (%s) attempt %s, %s to %s: %s\n' "$k" "$j" "${ADDR[$j]}" "$i" "$began" "$(date -u +%H:%M:%S.%3N)" "$answer" >>"$CORPUS/pairs.txt"
                if [ "$answer" = "m$j" ]; then PAIRS=$((PAIRS + 1)); break; fi
                sleep 2
            done
        done
    done
    while IFS= read -r line; do say "CHECK pair $line"; done <"$CORPUS/pairs.txt"
    say "CHECK pairs: $PAIRS of 6 answer"
}
state_and_wg() {
    local m
    for m in "${MS[@]}"; do
        on "$m" sqlite3 -readonly -json /var/lib/nca/state.db \
            "SELECT m.id, m.block, json_extract(m.info, '\$.advertise') AS advertise, o.public_key, o.port FROM machine m JOIN machine_overlay o ON o.machine = m.id WHERE m.joined = 1 ORDER BY m.id" \
            >"$CORPUS/$m.state.json"
        on "$m" wg show nca-wg endpoints >"$CORPUS/$m.endpoints"
        on "$m" wg show nca-wg allowed-ips >"$CORPUS/$m.allowed-ips"
        on "$m" wg show nca-wg public-key >"$CORPUS/$m.public-key"
        on "$m" wg show >"$CORPUS/$m.wg-show.txt"
        ip_of_m "$m" >"$CORPUS/$m.ip"
        docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$PREFIX-$m" >"$CORPUS/$m.container-ip"
        say "CHECK wg show on $m:"
        while IFS= read -r line; do say "CHECK   $line"; done <"$CORPUS/$m.wg-show.txt"
        say "CHECK state on $m: $(cat "$CORPUS/$m.state.json" | tr -d '\n')"
    done
    machines_listed "$CORPUS/machines.json"
}
pods_in_blocks() {
    python3 -I - "$CORPUS" "${ADDR[1]}" "${ADDR[2]}" "${ADDR[3]}" <<'PY'
import ipaddress, json, sys
root, addresses, good = sys.argv[1], sys.argv[2:5], True
rows = {r["advertise"].rsplit(":", 1)[0]: r for r in json.load(open(f"{root}/m1.state.json"))}
for k, address in enumerate(addresses, 1):
    ip = open(f"{root}/m{k}.container-ip").read().strip()
    same = ip == open(f"{root}/m{k}.ip").read().strip()
    row = rows.get(ip)
    inside = bool(row) and ipaddress.ip_address(address) in ipaddress.ip_network(row["block"])
    print(f"m{k}: container address {ip}{'' if same else ' (not the expected one)'}, pod p{k} {address} in block {row and row['block']}: {inside}")
    good = good and same and inside
sys.exit(0 if good else 1)
PY
}

# one cluster of one build; fills JOINED, PAIRS, PROFILE_OK, CLUSTER_OK, NOTE
CLUSTER_OK= PROFILE_OK= NOTE=
one_cluster() { # BINARY NAME
    CLUSTER_OK= PROFILE_OK= NOTE= JOINED= PAIRS=0
    local ready=1
    form_up "$1" || return 1
    say "CHECK binary $2 on m1: sha256 $(on m1 sha256sum /usr/local/bin/nca | cut -c1-64)"
    forward_drop || return 1
    form_cluster || return 1
    profile_check "$2-formed" || return 1
    PROFILE_OK=1
    label_machines || return 1
    stage "apps"
    deploy_apps http || return 1
    if until_true 180 apps_ready; then
        say "CHECK apps p1 p2 p3 ready"
    else
        ready= NOTE="not all apps ready within 180 s"
        say "CHECK apps: $NOTE: $(cat "$CORPUS"/status-p*.json | head -c 1500)"
    fi
    sleep 15
    find_pods || { NOTE="$NOTE; not one pod of each app on its machine"; say "CHECK pods: $NOTE"; return 1; }
    while IFS= read -r line; do say "CHECK $line"; done <"$CORPUS/pods.txt"
    pairs
    rules "$2-after-pairs"
    pod_cpu "$2-after-pairs"
    profile_check "$2-after" || { PROFILE_OK=; return 1; }
    [ -z "$ready" ] || CLUSTER_OK=1
}
form_down() {
    docker ps -aq --filter "name=^$PREFIX-" | xargs -r docker rm -f -v >/dev/null
    docker volume ls -q | grep "^$PREFIX-" | xargs -r docker volume rm >/dev/null
    docker network rm "$PREFIX-net" >/dev/null 2>&1
    [ ! -f "$BASE/work/registry-push-ref" ] || docker image rm "$(cat "$BASE/work/registry-push-ref")" >/dev/null 2>&1
    rm -rf "$BASE/work"
}

part_form() {
    local product control verdict detail
    if [ -n "$DRY" ]; then
        product=$VNET_PRODUCT_BIN control=$VNET_CONTROL_BIN
    else
        # The product binary before the control build writes over target/release.
        install -m 755 "$(cat "$HOME/nca123/rel/CURRENT")" "$BASE/bin/product"
        product=$BASE/bin/product
        say "CHECK product: $("$product" --version), sha256 $(sha256sum "$product" | cut -c1-64)"
        say "CHECK product is byte for byte the shipping binary ($SHIPPING_SHA256): $([ "$(sha256sum "$product" | cut -c1-64)" = "$SHIPPING_SHA256" ] && echo yes || echo NO)"
        build_ref control "$CONTROL_SHA" || { say "CHECK control build failed"; return 1; }
        control=$BASE/bin/control
    fi
    tracer_start || { say "CHECK tracer did not attach"; return 1; }

    stage "product"
    mark product
    one_cluster "$product" product
    detail="$JOINED; pairs $PAIRS of 6"
    if [ -z "$CLUSTER_OK" ]; then
        verdict=not-observed
        [ -z "$JOINED" ] || [[ $JOINED != *"exit "[1-9]* ]] || verdict=false
        result 1 "$verdict" "$detail; the steps did not all complete (see the CHECK lines)"
        result 3 not-observed "no cluster with pods"
    else
        state_and_wg
        pods_in_blocks >"$CORPUS/blocks.txt"
        local blocks=$?
        while IFS= read -r line; do say "CHECK $line"; done <"$CORPUS/blocks.txt"
        [ "$PAIRS" = 6 ] && [ "$blocks" = 0 ] && verdict=true || verdict=false
        result 1 "$verdict" "$detail"
        python3 -I "$V_BASE/compare.py" "$CORPUS" >"$CORPUS/compare.txt" 2>&1
        local same=$?
        while IFS= read -r line; do say "CHECK $line"; done <"$CORPUS/compare.txt"
        [ "$same" = 0 ] && verdict=true || verdict=false
        result 3 "$verdict" "$(grep -c '^ok' "$CORPUS/compare.txt") comparisons equal, $(grep -c '^DIFF' "$CORPUS/compare.txt") different"
    fi
    say "CHECK kernel log, profile wg, DENIED during the product cluster: $(denials product "$CORPUS/denials-product.txt")"
    collect "$BASE/work/fixture.log"
    local m
    for m in "${MS[@]}"; do
        say "CHECK product $m daemon log, overlay failures: $(grep -c 'overlay update failed\|overlay repair failed\|overlay session check failed' "$CORPUS/journal-$m.nca.log") lines"
    done
    tracer_stop
    publish
    local secrets
    secrets=$(judge_secrets)
    result 5 "${secrets%%$'\t'*}" "${secrets#*$'\t'}"
    form_down

    stage "control: $CONTROL_SHA"
    local first=$CORPUS
    CORPUS=$PRIV/control
    mkdir -p "$CORPUS"
    [ -n "$DRY" ] || { sudo apparmor_parser -r /etc/apparmor.d/wg; say "CHECK control: apparmor_parser -r /etc/apparmor.d/wg exit $?"; }
    mark control
    one_cluster "$control" control
    say "CHECK kernel log, profile wg, DENIED during the control cluster: $(denials control "$CORPUS/denials-control.txt")"
    say "CHECK   first of them: $(head -1 "$CORPUS/denials-control.txt")"
    collect "$BASE/work/fixture.log"
    for m in "${MS[@]}"; do
        say "CHECK control $m daemon log, overlay failures: $(grep -c 'overlay update failed\|overlay repair failed\|overlay session check failed' "$CORPUS/journal-$m.nca.log") lines; last: $(grep 'overlay' "$CORPUS/journal-$m.nca.log" | tail -1 | cut -c1-300)"
    done
    if [ -z "$PROFILE_OK" ] || [[ $JOINED != *"join m3 exit 0"* ]]; then
        say "RESULT control not run: profile in force ${PROFILE_OK:-no}; $JOINED; $NOTE"
        FAILED=1
    elif [ "$PAIRS" -lt 6 ]; then
        say "RESULT control as expected: the build of 8a44782f fails sentence 1, $PAIRS of 6 pairs answer; $JOINED; ${NOTE:-all apps ready}"
    else
        say "RESULT control NOT as expected: 6 of 6 pairs answer on the build of 8a44782f"
        FAILED=1
    fi
    form_down
    # Keys do not leave the runner in the control's logs either.
    mkdir -p "$PRIV/control-search/corpus" "$PRIV/control-search/secrets" "$PRIV/control-search/trace"
    mv "$CORPUS"/* "$PRIV/control-search/corpus/"
    cp "$PRIV/secrets/"*.overlay "$PRIV/control-search/secrets/"
    python3 -I "$V_BASE/search.py" "$PRIV/control-search" "$OUT/control" >"$OUT/control-search.json"
    CORPUS=$first
}

# ── part update ─────────────────────────────────────────────────────────────────────────────────

fix() { # a command of the 1.2.4 fixture
    local script=$1
    shift
    FIX_PREFIX=$PREFIX FIX_SUBNET=$SUBNET FIX_WORK=$BASE/fix FIX_UPD=$UPDDIR bash "$V_FIX/$script" "$@"
}
handshakes() { # mN -> "peer time" lines
    on "$1" wg show nca-wg latest-handshakes | tr '\t' ' '
}
all_shaken() {
    local m
    for m in "${MS[@]}"; do
        [ "$(handshakes "$m" | awk '$2 > 0' | wc -l)" = 2 ] || return 1
    done
}
sampler() {
    local m
    while [ -f "$PRIV/sampling" ]; do
        for m in "${MS[@]}"; do
            T=10 handshakes "$m" | awk -v t="$(now_up)" -v m="$m" '{print t, m, $1, $2}' ||
                true
            echo "$(now_up) $m . ." # one marker per reading of a machine
        done >>"$CORPUS/handshake-samples.txt"
        sleep 1
    done
}
updated() {
    on m1 nca --json update status 2>>"$PRIV/nca.err" >"$PRIV/status.json" || return 1
    printf '{"uptime": %s, "status": %s}\n' "$(now_up)" "$(tr -d '\n' <"$PRIV/status.json")" >>"$CORPUS/update-status.jsonl"
    python3 -I - "$PRIV/status.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
if s["state"] == "stopped":
    sys.exit(0)  # over, and not updated: the caller reads the state
done = (s["state"] == "idle" and s["target"] is None and s["version"] == "1.2.5" and len(s["machines"]) == 3
        and all(m["version"] == "1.2.5" and m["state"] == "updated" for m in s["machines"]))
sys.exit(0 if done else 1)
PY
}
connection_state() { # WHEN: the client's process and the connection, seen from both pods
    {
        echo "client process: $(on m1 docker exec "${CID[1]}" ps -o pid,args | grep "[n]c ${ADDR[2]} 8080" | tr -s ' ' | tr '\n' ';')"
        echo "client socket: $(on m1 docker exec "${CID[1]}" netstat -tn | grep "${ADDR[2]}:8080" | awk '{print $4, $5, $6}' | tr '\n' ';')"
        echo "server socket: $(on m2 docker exec "${CID[2]}" netstat -tn | grep ":8080 .*${ADDR[1]}:" | awk '{print $4, $5, $6}' | tr '\n' ';')"
    } >"$CORPUS/connection-$1.txt"
    while IFS= read -r line; do say "CHECK connection $1 the update: $line"; done <"$CORPUS/connection-$1.txt"
}

part_update() {
    local a b ra rb m
    if [ -n "$DRY" ]; then
        UPDDIR=$VNET_UPD
        ln -sf "${VNET_TEST_KEY:?}" "$PRIV/secrets/release.pem"
    else
        UPDDIR=$BASE/upd
        mkdir -p "$UPDDIR"
        fetch_ref "$BEFORE_SHA" && fetch_ref "$PRODUCT_SHA" || return 1
        FIX_REF=$BEFORE_SHA FIX_UPD=$UPDDIR bash "$V_FIX/releases.sh" patch A "$PRIV/A.patch" || return 1
        FIX_REF=$PRODUCT_SHA FIX_UPD=$UPDDIR bash "$V_FIX/releases.sh" patch A "$PRIV/B.patch" || return 1
        build_ref A "$BEFORE_SHA" "$PRIV/A.patch" || return 1
        build_ref B "$PRODUCT_SHA" "$PRIV/B.patch" || return 1
        install -m 755 "$BASE/bin/A" "$BASE/bin/B" "$UPDDIR/"
        ln -sf "$HOME/nca127/keys/test.key" "$PRIV/secrets/release.pem"
        FIX_UPD=$UPDDIR bash "$V_FIX/releases.sh" sign "$UPDDIR/A" 1.2.4 "$UPDDIR/release-A" --updates-from || return 1
        FIX_UPD=$UPDDIR bash "$V_FIX/releases.sh" sign "$UPDDIR/B" 1.2.5 "$UPDDIR/release-B" --updates-from 1.2.4 || return 1
    fi
    a=$(sha256sum "$UPDDIR/A" | cut -c1-64) b=$(sha256sum "$UPDDIR/B" | cut -c1-64)
    cp "$UPDDIR/release-A/release.json" "$CORPUS/release-A.json"
    cp "$UPDDIR/release-B/release.json" "$CORPUS/release-B.json"
    say "CHECK A $("$UPDDIR/A" --version) sha256 $a; B $("$UPDDIR/B" --version) sha256 $b"
    tracer_start || { say "CHECK tracer did not attach"; return 1; }
    mark update

    stage "cluster on A, source, updates declared (manual)"
    fix cluster.sh up --binary "$UPDDIR/A" --serve "$UPDDIR/release-A" --controllers 3 --workers 0 --manual \
        >"$CORPUS/fixture-up.log" 2>&1
    local rc=$?
    say "CHECK cluster on A (nca install, init, join): exit $rc"
    [ "$rc" = 0 ] || { tail -30 "$CORPUS/fixture-up.log" >>"$CORPUS/console.log"; return 1; }
    until_true 180 formed || { say "CHECK cluster did not form"; return 1; }
    profile_check before-update || return 1
    forward_drop || return 1
    label_machines || return 1
    deploy_apps echo || return 1
    until_true 180 apps_ready || { say "CHECK apps: not all ready within 180 s"; return 1; }
    sleep 15
    find_pods || { say "CHECK pods: not one pod of each app on its machine"; return 1; }
    while IFS= read -r line; do say "CHECK $line"; done <"$CORPUS/pods.txt"
    until_true 90 all_shaken || { say "CHECK handshakes: not all six non-zero within 90 s"; return 1; }

    for m in "${MS[@]}"; do
        say "CHECK containers on $m before: $(on "$m" docker ps --filter label=nca.alloc --format '{{.ID}} {{.Label "nca.alloc"}} {{.Status}}' | tr '\n' ';')"
    done
    rules before-update
    stage "connection p1 -> p2"
    on m1 docker exec -d "${CID[1]}" sh -c \
        '(i=0; while :; do i=$((i+1)); echo $i; sleep 0.2; done) | nc '"${ADDR[2]}"' 8080 | while read -r n; do read -r up idle </proc/uptime; echo "$n $up"; done >/tmp/conn.log'
    local opened
    opened=$(now_up)
    sleep 15
    connection_state before
    for m in "${MS[@]}"; do
        handshakes "$m" | sed "s/^/$m /" >>"$CORPUS/handshakes-before.txt"
        on "$m" wg show >"$CORPUS/$m.wg-show-before.txt"
    done
    : >"$PRIV/sampling"
    sampler &
    local sampler_pid=$!
    sleep 5
    local t0 t1 outcome
    fix source.sh publish "$UPDDIR/release-B"
    t0=$(now_up)
    stage "nca update"
    on m1 nca --json update >"$CORPUS/update-start.out" 2>&1
    say "CHECK nca update on m1: exit $?, $(head -c 600 "$CORPUS/update-start.out" | tr '\n' ' ')"
    until_true 600 updated
    outcome=$?
    t1=$(now_up)
    say "CHECK update over after $(python3 -c "print(round($t1 - $t0, 1))") s (deadline reached: $([ "$outcome" = 0 ] && echo no || echo yes)): $(tr -d '\n' <"$PRIV/status.json" 2>/dev/null | head -c 1200)"
    sleep 30
    rm -f "$PRIV/sampling"
    wait "$sampler_pid"
    for m in "${MS[@]}"; do
        handshakes "$m" | sed "s/^/$m /" >>"$CORPUS/handshakes-after.txt"
        on "$m" wg show >"$CORPUS/$m.wg-show-after.txt"
    done
    connection_state after
    rules after-update
    pod_cpu after-update
    local t2
    t2=$(now_up)
    on m1 docker exec "${CID[1]}" cat /tmp/conn.log >"$CORPUS/conn.log"

    local versions=0
    for m in "${MS[@]}"; do
        local sha version
        sha=$(on "$m" sha256sum /usr/local/bin/nca | cut -c1-64)
        version=$(on "$m" nca version 2>&1 | tr '\n' ' ')
        say "CHECK after the update $m: binary sha256 $sha, nca version: $version"
        [ "$sha" != "$b" ] || versions=$((versions + 1))
        say "CHECK containers on $m: $(on "$m" docker ps --filter label=nca.alloc --format '{{.ID}} {{.Label "nca.alloc"}} {{.Status}}' | tr '\n' ';')"
    done
    profile_check after-update || return 1
    for m in "${MS[@]}"; do
        say "CHECK wg show before and after on $m:"
        while IFS= read -r line; do say "CHECK   before $line"; done <"$CORPUS/$m.wg-show-before.txt"
        while IFS= read -r line; do say "CHECK   after  $line"; done <"$CORPUS/$m.wg-show-after.txt"
    done

    python3 -I - "$CORPUS" "$t0" "$t1" "$t2" "$opened" "$versions" "$outcome" "$PRIV/status.json" >"$CORPUS/update-analysis.txt" <<'PY'
import json, sys
root, t0, t1, t2, opened = sys.argv[1], *(float(x) for x in sys.argv[2:6])
versions, outcome, status = int(sys.argv[6]), int(sys.argv[7]), json.load(open(sys.argv[8]))


def rows(name):
    return {(m, k): int(v) for m, k, v in (l.split() for l in open(f"{root}/{name}"))}


def part(name):
    return dict(l.rstrip("\n").split(": ", 1) for l in open(f"{root}/{name}"))


update_ok = (outcome == 0 and versions == 3 and status["state"] == "idle" and status["version"] == "1.2.5"
             and all(m["version"] == "1.2.5" for m in status["machines"]))
print(f"UPDATE {'ok' if update_ok else 'NOT ok'}: state {status['state']}, version {status['version']}, {versions} of 3 machines hold B")

before, after = rows("handshakes-before.txt"), rows("handshakes-after.txt")
held = len(before) == 6 and set(after) == set(before)
for key in sorted(before):
    b, a = before[key], after.get(key, 0)
    good = a != 0 and a >= b
    held = held and good and b != 0
    print(f"HANDSHAKE {key[0]} peer {key[1]}: before {b}, after {a} ({'+' if a >= b else ''}{a - b} s) {'ok' if good else 'NOT ok'}")

last, short, zero, back, readings = {}, 0, 0, 0, 0
current = {}
for line in open(f"{root}/handshake-samples.txt"):
    t, machine, peer, value = line.split()
    if peer == ".":
        readings += 1
        if len(current.get(machine, {})) != 2:
            short += 1
        current[machine] = {}
        continue
    value = int(value)
    current.setdefault(machine, {})[peer] = value
    zero += value == 0
    back += value < last.get((machine, peer), 0)
    last[(machine, peer)] = value
samples_ok = readings > 0 and not (short or zero or back)
print(f"SAMPLES {readings} readings of one machine each: {short} without both peers, {zero} values zero, {back} lower than the one before")

lines = [(int(n), float(t)) for n, t in (l.split() for l in open(f"{root}/conn.log") if len(l.split()) == 2)]
numbers = [n for n, _ in lines]
consecutive = bool(numbers) and numbers == list(range(1, len(numbers) + 1))
window = [t for _, t in lines if t0 - 10 <= t]
gaps = [b - a for a, b in zip(window, window[1:])]
largest = max(gaps, default=999.0)
tail = max(t2 - window[-1], 0.0) if window else 999.0
whole = max((b - a for (_, a), (_, b) in zip(lines, lines[1:])), default=999.0)
after_end = sum(1 for _, t in lines if t > t1)
first_b, first_a = part("connection-before.txt"), part("connection-after.txt")
same = all(first_b[k] == first_a[k] and first_b[k] for k in first_b) and "ESTABLISHED" in first_b["client socket"]
open_ok = consecutive and same and largest <= 5 and tail <= 5 and after_end > 0
print(f"CONNECTION {len(lines)} lines came back, numbers 1..{numbers[-1] if numbers else 0} "
      f"{'with none missing' if consecutive else 'NOT consecutive'}; largest gap from 10 s before nca update {largest:.2f} s "
      f"(whole connection {whole:.2f} s), {tail:.2f} s from the last line to the last reading; {after_end} lines after the update was over; "
      f"same process and socket before and after: {same}")
print(f"VERDICTS update={int(update_ok)} handshakes={int(held)} samples={int(samples_ok)} connection={int(open_ok)}")
PY
    local rca=$?
    while IFS= read -r line; do say "CHECK $line"; done <"$CORPUS/update-analysis.txt"
    local verdicts
    verdicts=$(sed -n 's/^VERDICTS //p' "$CORPUS/update-analysis.txt")
    if [ "$rca" != 0 ] || [ -z "$verdicts" ]; then
        result 4 not-observed "the analysis did not finish"
    elif [ "$verdicts" = "update=1 handshakes=1 samples=1 connection=1" ]; then
        result 4 true "$verdicts"
    else
        result 4 false "$verdicts"
    fi
    say "CHECK kernel log, profile wg, DENIED during the update run: $(denials update "$CORPUS/denials-update.txt")"
}

update_finish() {
    local m
    collect "$BASE/fix/fixture.log"
    for m in "${MS[@]}"; do
        say "CHECK $m daemon log, warnings and errors: $(grep -cE ' (WARN|ERROR) ' "$CORPUS/journal-$m.nca.log") lines"
        while IFS= read -r line; do say "CHECK   $line"; done < <(grep -E ' (WARN|ERROR) ' "$CORPUS/journal-$m.nca.log" | tail -8 | cut -c1-300)
    done
    tracer_stop
    publish
    local secrets
    secrets=$(judge_secrets)
    result 5 "${secrets%%$'\t'*}" "${secrets#*$'\t'}"
    fix cluster.sh down
    rm -rf "$BASE/fix/api_key" "$BASE/fix/src"
}

# ── main ────────────────────────────────────────────────────────────────────────────────────────

STARTED=$(date +%s)
cleanup() {
    rm -f "$PRIV/sampling"
    docker rm -f "$TRACER" >/dev/null 2>&1
    # The console, last: copied to OUT with anything secret replaced.
    if [ -d "$PRIV" ]; then
        mkdir -p "$PRIV/last/corpus" "$PRIV/last/secrets" "$PRIV/last/trace"
        cp "$CORPUS/console.log" "$CORPUS/results.tsv" "$PRIV/last/corpus/" 2>/dev/null
        cp "$PRIV/secrets/"* "$PRIV/last/secrets/" 2>/dev/null
        cp "$PRIV/trace/keys.raw" "$PRIV/last/trace/" 2>/dev/null
        python3 -I "$V_BASE/search.py" "$PRIV/last" "$OUT/$PART-console" >"$OUT/$PART-console-search.json" 2>&3
        python3 -I -c 'import json,sys; r=json.load(open(sys.argv[1])); print("CHECK console output searched for", r["keys_searched"], "keys, hits:", r["hits"] or "none")' "$OUT/$PART-console-search.json" >&3
        rm -rf "$PRIV"
    fi
}
trap cleanup EXIT

stage "VNET-004 part $PART${DRY:+ (try on a laptop, no evidence)}"
host_facts
if [ -z "$DRY" ]; then
    fetch_ref "$PRODUCT_SHA"
    say "CHECK product sources: files that differ between ${PRODUCT_SHA:0:8} and $(git -C "$V_ROOT" rev-parse --short=8 HEAD) outside docs/: $(git -C "$V_ROOT" diff --name-only "$PRODUCT_SHA" HEAD -- . ':!docs' | tr '\n' ' ')(end)"
fi
if [ "$PART" = form ]; then
    part_form || { say "CHECK part form stopped early"; FAILED=1; collect "$BASE/work/fixture.log"; tracer_stop; publish; form_down; }
else
    UPDDIR=
    part_update
    rc=$?
    [ "$rc" = 0 ] || { say "CHECK part update stopped early"; result 4 not-observed "the steps before the update did not all complete"; }
    update_finish
fi
left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -E "^${PREFIX}t?-" || true)
say "CHECK left in Docker with the prefix $PREFIX: ${left:-nothing}"
stage "done; $(uptime)"
exit "$FAILED"
