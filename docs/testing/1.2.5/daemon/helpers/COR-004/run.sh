#!/usr/bin/env bash
# COR-004 on 1.2.5: missing host prerequisites are refused by name. Read EXPECTED.md first.
#
#   run.sh golden                      make the provisioned disk the virtual machines start from
#   run.sh product|control BINARY OUT  the check: virtual machines (parts `setup`, `vmjoin`), then the
#                                      fixture's machine containers (part `ct`). PARTS="..." picks parts.
#   run.sh clean                       remove the virtual machines, their disks and the cloud image
#
# Every observation is one line of OUT/checks.tsv: part, item, what, true|false, detail. Command output
# that may hold a key stays in a 0600 directory outside the clone; OUT gets it with credentials replaced.
set -u
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$HERE/../shared
export FIX_PREFIX=${FIX_PREFIX:-nca-o2} FIX_SUBNET=${FIX_SUBNET:-172.31.163}
WORK=$HOME/nca127/live-$FIX_PREFIX
VMW=$WORK/vm
LAN=(mcast=230.0.2.63:22290,localaddr=127.0.0.1)
declare -A PORT=([golden]=22263 [s]=22264 [a]=22265 [b]=22266)
declare -A NR=([golden]=9 [s]=5 [a]=1 [b]=2)
umask 077
mkdir -p "$WORK" "$VMW"

q() { "$HOME/nca127/bin/quiet" wait; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
log() { printf '[%s load %s] %s\n' "$(date +%T)" "$(cut -d' ' -f1-3 /proc/loadavg)" "$*" | tee -a "$OUT/run.log"; }

# ── virtual machines ───────────────────────────────────────────────────────────────────────────

vmsh() { # NAME ACTION...
    local n=$1
    shift
    VM_DIR=$VMW/$n VM_SSH_PORT=${PORT[$n]} VM_CPUS=2 VM_MEM_MB=2560 VM_DISK=14G \
        VM_EXTRA="-netdev socket,id=lan,${LAN[0]} -device virtio-net-pci,netdev=lan,mac=52:54:00:63:00:0${NR[$n]}" \
        bash "$HERE/vm.sh" "$@"
}

# mrun HANDLE SCRIPT: a shell line as root on `vm:NAME` or `ct:mN`, stdin passed through.
mrun() {
    local h=$1
    case $h in
    vm:*) vmsh "${h#vm:}" ssh "sudo bash -c $(printf %q "$2")" ;;
    ct:*) timeout 300 docker exec -i "$FIX_PREFIX-${h#ct:}" bash -c "$2" ;;
    esac
}
guest() { mrun "$1" "bash /opt/cor004/guest.sh $2" </dev/null; }
put() { mrun "$1" "mkdir -p \$(dirname $3) && cat >$3" <"$2"; }

golden() {
    OUT=$WORK/golden
    mkdir -p "$OUT"
    q
    [ ! -e "$VMW/golden/disk.qcow2" ] || { echo "golden exists"; return 0; }
    log "golden: create (cloud image, cloud-init installs Docker)"
    vmsh golden create 2>&1 | tee -a "$OUT/run.log"
    mrun vm:golden 'DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends wireguard-tools nftables >/dev/null && echo packages ok' </dev/null 2>&1 | tee -a "$OUT/run.log"
    docker save caddy:2.11.3 coredns/coredns:1.13.1 | mrun vm:golden 'docker load' 2>&1 | tee -a "$OUT/run.log"
    put vm:golden "$HERE/guest.sh" /opt/cor004/guest.sh
    put vm:golden "$HERE/apiproxy.pl" /opt/cor004/apiproxy.pl
    mrun vm:golden 'uname -r; . /etc/os-release; echo "$PRETTY_NAME"; docker version --format "Docker {{.Server.Version}} API {{.Server.APIVersion}}"
        for m in wireguard br_netfilter nf_tables; do echo "$m: $(modinfo -F filename $m)"; done
        grep -E "/(wireguard|br_netfilter|nf_tables)\.ko" /lib/modules/$(uname -r)/modules.builtin || echo "none of the three is built in"
        command -v nca || echo "no nca on the golden disk"; fstrim -a 2>/dev/null; sync' </dev/null 2>&1 | tee "$OUT/guest-facts.txt" | tee -a "$OUT/run.log"
    vmsh golden stop
    log "golden: ready"
}

new_vm() { # NAME: a fresh disk on the golden one, booted, on the private link 10.99.0.NR, with the binary
    local n=$1 nr=${NR[$1]}
    q
    vmsh "$n" destroy >/dev/null 2>&1
    mkdir -p "$VMW/$n"
    cp -a "$VMW/golden/ssh" "$VMW/$n/"
    cp "$VMW/golden/seed.img" "$VMW/$n/"
    qemu-img create -q -f qcow2 -F qcow2 -b "$VMW/golden/disk.qcow2" "$VMW/$n/disk.qcow2"
    vmsh "$n" start >>"$OUT/vm.log" 2>&1 || { log "virtual machine $n did not start"; return 1; }
    mrun "vm:$n" "echo '127.0.1.1 vm-$n' >>/etc/hosts; hostnamectl set-hostname vm-$n
        dev=\$(ip -o link | grep -i '52:54:00:63:00:0$nr' | awk -F': ' '{print \$2}')
        ip link set \$dev up; ip addr add 10.99.0.$nr/24 dev \$dev
        for i in \$(seq 90); do timeout 10 docker info >/dev/null 2>&1 && break; sleep 1; done" </dev/null
    put "vm:$n" "$BIN" /usr/local/bin/nca
    mrun "vm:$n" 'chmod 755 /usr/local/bin/nca; echo "$(hostname): kernel $(uname -r), $(sha256sum /usr/local/bin/nca | cut -d" " -f1), $(nca version | tr "\n" " ")"' </dev/null | tee -a "$OUT/hosts.txt"
}
drop_vm() { vmsh "$1" destroy >>"$OUT/vm.log" 2>&1; }

# ── observations ───────────────────────────────────────────────────────────────────────────────

check() { # PART ITEM WHAT STATUS DETAIL
    local v=false
    [ "$4" = 0 ] && v=true
    printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$v" "$(printf '%s' "$5" | tr '\t\n' '  ' | head -c 700)" >>"$OUT/checks.tsv"
    log "CHECK $v [$1 $2] $3: $(printf '%s' "$5" | tr '\n' ' ' | head -c 300)"
}

LOAD_WAITED=0
wait_load() {
    [ "$MODE" = product ] || return 0
    local t0=$SECONDS
    while awk '{ exit !($1 >= 8) }' /proc/loadavg; do
        if [ $((LOAD_WAITED + SECONDS - t0)) -ge 1800 ]; then
            log "load not below 8 and the 30 minutes of waiting are used up: going on"
            break
        fi
        sleep 30
    done
    LOAD_WAITED=$((LOAD_WAITED + SECONDS - t0))
    log "before a bounded command (waited $((SECONDS - t0)) s, $LOAD_WAITED s in all): $(uptime)"
}

# run_cmd HANDLE LABEL COMMAND STDIN: RC, SECS; stderr in OUT/LABEL.err, stdout in OUT/LABEL.out (redacted)
run_cmd() {
    local t0=$EPOCHREALTIME
    printf '%s' "$4" | mrun "$1" "timeout 200 $3" >"$SECRET/$2.out" 2>"$SECRET/$2.err"
    RC=$?
    SECS=$(awk -v a="$t0" -v b="$EPOCHREALTIME" 'BEGIN { printf "%.2f", b - a }')
    redact <"$SECRET/$2.out" >"$OUT/$2.out"
    redact <"$SECRET/$2.err" >"$OUT/$2.err"
    log "$2: \`$3\` exit $RC after $SECS s, stdout $(wc -c <"$SECRET/$2.out") bytes, stderr: $(tr '\n' '|' <"$OUT/$2.err" | head -c 600)"
}

premise() { # PART ITEM HANDLE missing|present
    local s
    s=$(guest "$3" "state $2")
    [ "${s%%:*}" = "$4" ]
    check "$1" "$2" "premise: the item is $4" $? "$s"
}

names_item() { # ITEM FILE
    case $1 in
    wireguard) grep -qE 'WireGuard' "$2" ;;
    br_netfilter) grep -qE 'br_netfilter' "$2" ;;
    nf_tables) grep -qE 'inet family' "$2" ;;
    docker_stopped) grep -qE 'Docker Engine is not reachable' "$2" ;;
    docker_api) grep -qE 'API 1\.24' "$2" && grep -qE '1\.42' "$2" ;;
    esac
}

refusal_checks() { # PART ITEM LABEL
    [ "$RC" = 1 ]
    check "$1" "$2" "$3 exits 1" $? "exit $RC after $SECS s"
    names_item "$2" "$OUT/$3.err"
    check "$1" "$2" "$3 stderr names the item" $? "$(cat "$OUT/$3.err")"
}

same_snapshot() { # PART ITEM LABEL
    local d
    d=$(diff "$OUT/$3.snap-before" "$OUT/$3.snap-after")
    [ -z "$d" ]
    check "$1" "$2" "$3 changed nothing on the machine" $? "${d:-$(wc -l <"$OUT/$3.snap-before") snapshot lines equal}"
}

no_unit_no_cluster() { # PART ITEM HANDLE LABEL
    local units status rc
    units=$(mrun "$3" 'ls -d /etc/systemd/system/nca* /etc/systemd/system/*.wants/nca* 2>/dev/null; systemctl list-unit-files "nca*" --no-legend' </dev/null)
    [ -z "$units" ]
    check "$1" "$2" "$4: the machine has no unit" $? "${units:-no nca unit}"
    status=$(mrun "$3" 'nca status --json 2>&1; echo "status exit $?"; [ -e /var/lib/nca ] && echo "/var/lib/nca exists" || echo "/var/lib/nca absent"' </dev/null)
    grep -q 'not running' <<<"$status" && grep -q '/var/lib/nca absent' <<<"$status"
    check "$1" "$2" "$4: the machine has no cluster" $? "$status"
}

machine_list() { # HANDLE: id role address state, one line each
    mrun "$1" 'nca --json machines' </dev/null 2>>"$OUT/list.err" |
        python3 -c 'import json,sys
for m in sorted(json.load(sys.stdin)["items"], key=lambda m: m["id"]): print(m["id"], m["role"], m["address"], m["state"])'
}
invite() { # HANDLE: a worker's join token on stdout
    mrun "$1" 'nca --json machine invite --role worker' </dev/null 2>>"$OUT/list.err" |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])'
}

# ready PART ITEM LABEL LIST-HANDLE KNOWN-IDS T0: the machine that is not among KNOWN-IDS is active
ready() {
    local ok=1 el line=""
    while :; do
        line=$(machine_list "$4" 2>/dev/null | awk -v k=" $5 " 'index(k, " " $1 " ") == 0')
        el=$(awk -v a="$6" -v b="$EPOCHREALTIME" 'BEGIN { printf "%.1f", b - a }')
        if [ -n "$line" ] && [ "$(awk '$4 != "active"' <<<"$line" | wc -l)" = 0 ]; then ok=0; break; fi
        awk -v e="$el" 'BEGIN { exit !(e > 60) }' && break
        sleep 0.5
    done
    awk -v e="$el" 'BEGIN { exit !(e <= 60) }' || ok=1
    check "$1" "$2" "$3: the machine is ready within 60 s" $ok "seen ${line:-no such machine} $el s after the command started; $(uptime)"
}

success_setup() { # PART ITEM HANDLE LABEL COMMAND
    wait_load
    local t0=$EPOCHREALTIME
    run_cmd "$3" "$4" "$5" ""
    [ "$RC" = 0 ]
    check "$1" "$2" "$4: the same command exits 0 with the item restored" $? "exit $RC after $SECS s; $(tail -c 300 "$OUT/$4.err")"
    ready "$1" "$2" "$4" "$3" "" "$t0"
}

journal() { mrun "$1" 'journalctl -u nca --no-pager 2>/dev/null | tail -25' </dev/null | redact >"$OUT/$2.journal"; }

# ── part setup: one fresh virtual machine per item ─────────────────────────────────────────────

part_setup() {
    local item label
    for item in ${SETUP_ITEMS:-docker_stopped docker_api wireguard br_netfilter nf_tables}; do
        log "== setup, $item"
        new_vm s || continue
        label=setup-$item
        guest vm:s "break $item" 2>&1 | tee -a "$OUT/run.log"
        premise setup "$item" vm:s missing
        guest vm:s snap >"$OUT/$label-refused.snap-before"
        run_cmd vm:s "$label-refused" "nca setup" ""
        guest vm:s snap >"$OUT/$label-refused.snap-after"
        premise setup "$item" vm:s missing
        refusal_checks setup "$item" "$label-refused"
        no_unit_no_cluster setup "$item" vm:s "$label-refused"
        same_snapshot setup "$item" "$label-refused"
        if [ "$MODE" = product ]; then
            guest vm:s "restore $item" 2>&1 | tee -a "$OUT/run.log"
            premise setup "$item" vm:s present
            success_setup setup "$item" vm:s "$label-again" "nca setup"
            journal vm:s "$label"
        fi
        drop_vm s
    done
}

# ── part vmjoin: the kernel items for `nca join`, two virtual machines ─────────────────────────

part_vmjoin() {
    local item label token before after cmd t0 st
    log "== vmjoin: the cluster on virtual machine a"
    new_vm a || return 1
    run_cmd vm:a vmjoin-cluster "nca setup --advertise 10.99.0.1:7400" ""
    check vmjoin cluster "premise: the first virtual machine is a cluster" "$RC" "exit $RC after $SECS s"
    for item in ${JOIN_ITEMS:-wireguard br_netfilter nf_tables}; do
        log "== join, $item"
        new_vm b || continue
        label=vmjoin-$item
        guest vm:b "break $item" 2>&1 | tee -a "$OUT/run.log"
        premise vmjoin "$item" vm:b missing
        token=$(invite vm:a)
        [ -n "$token" ]
        check vmjoin "$item" "premise: a join token" $? "${#token} characters"
        before=$(machine_list vm:a)
        cmd="nca join --peer 10.99.0.1:7400 --token-stdin --advertise 10.99.0.2:7400"
        guest vm:b snap >"$OUT/$label-refused.snap-before"
        run_cmd vm:b "$label-refused" "$cmd" "$token"
        guest vm:b snap >"$OUT/$label-refused.snap-after"
        premise vmjoin "$item" vm:b missing
        refusal_checks vmjoin "$item" "$label-refused"
        sleep 3
        after=$(machine_list vm:a)
        [ "$before" = "$after" ]
        check vmjoin "$item" "$label-refused: the machine list is unchanged" $? "before: $before / after: $after"
        no_unit_no_cluster vmjoin "$item" vm:b "$label-refused"
        same_snapshot vmjoin "$item" "$label-refused"
        if [ "$MODE" = product ]; then
            guest vm:b "restore $item" 2>&1 | tee -a "$OUT/run.log"
            premise vmjoin "$item" vm:b present
            wait_load
            t0=$EPOCHREALTIME
            run_cmd vm:b "$label-again" "$cmd" "$token"
            [ "$RC" = 0 ]
            check vmjoin "$item" "$label-again: the same command exits 0 with the item restored" $? "exit $RC after $SECS s; $(cat "$OUT/$label-again.out" | head -c 200) $(tail -c 300 "$OUT/$label-again.err")"
            ready vmjoin "$item" "$label-again" vm:a "$(awk '{ print $1 }' <<<"$before" | tr '\n' ' ')" "$t0"
            journal vm:b "$label"
            st=$(mrun vm:b 'nca machine leave 2>&1' </dev/null)
            log "b leaves: $st; list on a: $(machine_list vm:a)"
        fi
        if [ "$MODE" = control ]; then
            # A join the control let through is taken back, so the next item starts from one machine.
            log "control, b leaves: $(mrun vm:b 'nca machine leave 2>&1' </dev/null)"
        fi
        token=
        drop_vm b
    done
    drop_vm a
}

# ── part ct: the fourth and fifth machine of the fixture's cluster ─────────────────────────────

ct_refused_join() { # PART ITEM MACHINE LABEL TOKEN COMMAND [left]
    local before after m=ct:$3
    before=$(machine_list ct:m1)
    guest "$m" "snap ${7:-}" >"$OUT/$4.snap-before"
    run_cmd "$m" "$4" "$6" "$5"
    guest "$m" "snap ${7:-}" >"$OUT/$4.snap-after"
    premise "$1" "$2" "$m" missing
    refusal_checks "$1" "$2" "$4"
    sleep 3
    after=$(machine_list ct:m1)
    [ "$before" = "$after" ]
    check "$1" "$2" "$4: the machine list is unchanged" $? "before: $before / after: $after"
    same_snapshot "$1" "$2" "$4"
}

ct_join_again() { # PART ITEM MACHINE LABEL TOKEN COMMAND
    local t0 known
    known=$(machine_list ct:m1 | awk '{ print $1 }' | tr '\n' ' ')
    wait_load
    t0=$EPOCHREALTIME
    run_cmd "ct:$3" "$4" "$6" "$5"
    [ "$RC" = 0 ]
    check "$1" "$2" "$4: the same command exits 0 with the item restored" $? "exit $RC after $SECS s; $(head -c 200 "$OUT/$4.out") $(tail -c 300 "$OUT/$4.err")"
    ready "$1" "$2" "$4" ct:m1 "$known" "$t0"
}

in_no_cluster() { # HANDLE
    mrun "$1" 'nca --json status 2>&1 || true' </dev/null | grep -qE '"initialised": ?false|not running'
}

part_ct() {
    local m token cmd item label st
    q
    while [ "$("$HOME/nca127/bin/clusters")" -ge 9 ]; do
        log "9 or more clusters are up: waiting"
        sleep 60
    done
    log "== ct: three controllers (cluster.sh up), then m4 and m5"
    bash "$SHARED/cluster.sh" up --binary "$BIN" --controllers 3 --workers 0 2>&1 | redact | tee -a "$OUT/run.log"
    [ "${PIPESTATUS[0]}" = 0 ] || { log "cluster.sh up failed"; return 1; }
    bash "$SHARED/cluster.sh" add 2>&1 | tee -a "$OUT/run.log"
    bash "$SHARED/cluster.sh" add 2>&1 | tee -a "$OUT/run.log"
    log "clusters up: $("$HOME/nca127/bin/clusters")"
    for m in m4 m5; do
        put "ct:$m" "$HERE/guest.sh" /opt/cor004/guest.sh
        put "ct:$m" "$HERE/apiproxy.pl" /opt/cor004/apiproxy.pl
        mrun "ct:$m" 'echo "$(hostname): container, kernel $(uname -r), $(sha256sum /usr/local/bin/nca | cut -d" " -f1), Docker $(docker version --format "{{.Server.Version}} API {{.Server.APIVersion}}")"' </dev/null | tee -a "$OUT/hosts.txt"
    done

    for item in docker_stopped docker_api; do
        m=m4
        [ "$item" = docker_api ] && m=m5
        label=join-$item
        log "== ct join, $item, $m"
        in_no_cluster "ct:$m"
        check ct "$item" "premise: $m is in no cluster" $? "nca --json status"
        token=$(invite ct:m1)
        [ -n "$token" ]
        check ct "$item" "premise: a join token" $? "${#token} characters"
        cmd="nca join --peer $FIX_SUBNET.11:7400 --token-stdin --advertise $FIX_SUBNET.$((10 + ${m#m})):7400"
        guest "ct:$m" "break $item" 2>&1 | tee -a "$OUT/run.log"
        premise ct "$item" "ct:$m" missing
        ct_refused_join ct "$item" "$m" "$label-refused" "$token" "$cmd"
        no_unit_no_cluster ct "$item" "ct:$m" "$label-refused"
        if [ "$MODE" = product ]; then
            guest "ct:$m" "restore $item" 2>&1 | tee -a "$OUT/run.log"
            premise ct "$item" "ct:$m" present
            ct_join_again ct "$item" "$m" "$label-again" "$token" "$cmd"
            journal "ct:$m" "$label"
        else
            guest "ct:$m" "restore $item" >>"$OUT/run.log" 2>&1
        fi
        token=
    done

    log "== ct left: m4 leaves the cluster and keeps its daemon"
    st=$(mrun ct:m4 'nca machine leave 2>&1' </dev/null)
    log "leave: $st"
    for _ in $(seq 60); do
        mrun ct:m4 'nca --json status 2>/dev/null' </dev/null | grep -qE '"initialised": ?false' && break
        sleep 2
    done
    sleep 5
    st=$(mrun ct:m4 'echo "unit $(systemctl is-active nca)"; nca --json status' </dev/null 2>&1)
    grep -q 'unit active' <<<"$st" && grep -qE '"initialised": ?false' <<<"$st"
    check left docker_stopped "premise: m4 has a running daemon and no cluster" $? "$st"
    log "list on m1: $(machine_list ct:m1)"
    token=$(invite ct:m1)
    cmd="nca join --peer $FIX_SUBNET.11:7400 --token-stdin --advertise $FIX_SUBNET.14:7400"
    guest ct:m4 "break docker_stopped" 2>&1 | tee -a "$OUT/run.log"
    premise left docker_stopped ct:m4 missing
    ct_refused_join left docker_stopped m4 left-join-refused "$token" "$cmd" left
    in_no_cluster ct:m4
    check left docker_stopped "left-join-refused: m4 is in no cluster" $? "nca --json status"
    local before after
    before=$(machine_list ct:m1)
    guest ct:m4 "snap left" >"$OUT/left-setup-refused.snap-before"
    run_cmd ct:m4 left-setup-refused "nca setup" ""
    guest ct:m4 "snap left" >"$OUT/left-setup-refused.snap-after"
    premise left docker_stopped ct:m4 missing
    refusal_checks left docker_stopped left-setup-refused
    in_no_cluster ct:m4
    check left docker_stopped "left-setup-refused: m4 has no cluster" $? "$(mrun ct:m4 'nca --json status 2>&1' </dev/null)"
    after=$(machine_list ct:m1)
    [ "$before" = "$after" ]
    check left docker_stopped "left-setup-refused: the machine list is unchanged" $? "before: $before / after: $after"
    same_snapshot left docker_stopped left-setup-refused
    if [ "$MODE" = product ]; then
        guest ct:m4 "restore docker_stopped" 2>&1 | tee -a "$OUT/run.log"
        premise left docker_stopped ct:m4 present
        ct_join_again left docker_stopped m4 left-join-again "$token" "$cmd"
        journal ct:m4 left
    fi
    token=
    bash "$SHARED/cluster.sh" down 2>&1 | tee -a "$OUT/run.log"
}

# ───────────────────────────────────────────────────────────────────────────────────────────────

case ${1:-} in
golden)
    MODE=product
    golden
    ;;
product | control)
    MODE=$1
    BIN=$(realpath "$2")
    OUT=$(realpath -m "$3")
    mkdir -p "$OUT"
    SECRET=$WORK/secret-$MODE
    mkdir -p "$SECRET"
    : >"$OUT/checks.tsv"
    log "start: COR-004 $MODE, binary $(sha256sum "$BIN" | cut -d' ' -f1), $("$BIN" version | tr '\n' ' '), clone at $(git -C "$ROOT" rev-parse --short HEAD); $(uptime)"
    for p in ${PARTS:-setup vmjoin ct}; do
        log "==== part $p: start: $(uptime)"
        "part_$p"
        log "==== part $p: end: $(uptime)"
    done
    rm -rf "$SECRET"
    log "end: $(awk -F'\t' '$4 == "true"' "$OUT/checks.tsv" | wc -l) observations true, $(awk -F'\t' '$4 == "false"' "$OUT/checks.tsv" | wc -l) false; $(uptime)"
    ;;
clean)
    OUT=$WORK/golden
    for n in s a b golden; do vmsh "$n" destroy --image; done
    rm -rf "$VMW" "$WORK"/secret-*
    ;;
*) sed -n '2,11p' "$0" >&2; exit 2 ;;
esac
