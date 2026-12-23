#!/usr/bin/env bash
# COR-004 on the commit that ships, on GitHub-hosted runners. Read EXPECTED.md first. A copy of
# ../runner/run.sh: the machine under test of `nca setup` is the runner itself, the cluster of the join
# part is machine containers on it, and the control is built on the runner. Added: the jobs of the
# three kernel items also run the `vmjoin` part of ../run.sh, as committed, on virtual machines in the
# runner, because `nca join` with a kernel item missing needs a machine with its own kernel.
#
#   run.sh ITEM OUT         one job per missing item: docker_stopped docker_api wireguard br_netfilter
#                           nf_tables
#   run.sh control OUT      the control build against all five items (`setup`) and both Docker items (`join`)
#   run.sh control_vm OUT   the control build against the three kernel items (`join`, virtual machines)
#   run.sh control_nf OUT   the control's `nf_tables` item again, alone (EXPECTED.md, last section)
#
# Through .github/workflows/record.yml:
#   gh workflow run record.yml --ref BRANCH -f record=COR-004 -f ref=BRANCH \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/COR-004/final/run.sh ITEM "$RECORD_OUT"'
#
# Every observation is one line of OUT/checks.tsv: part, item, what, true|false, detail. Command output
# that may hold a key stays in a 0700 directory outside the upload; OUT gets it with credentials replaced.
set -u
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
if [ "${GITHUB_ACTIONS:-}" != true ]; then
    echo "run.sh: only on a GitHub-hosted runner: it takes the machine's kernel modules and Docker away" >&2
    exit 2
fi
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
SHARED=$HERE/../../shared
export FIX_PREFIX=nca-o2b FIX_SUBNET=172.31.164
WORK=$HOME/nca127/live-$FIX_PREFIX
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPING_SHA256=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
ITEMS="docker_stopped docker_api wireguard br_netfilter nf_tables"
KERNEL_ITEMS="wireguard br_netfilter nf_tables"

PART=${1:?item or control}
mkdir -p "${2:?output directory}"
OUT=$(cd "$2" && pwd)
VM=0
case $PART in
control | control_nf) MODE=control ;;
control_vm) MODE=control VM=1 ;;
docker_stopped | docker_api) MODE=product ;;
wireguard | br_netfilter | nf_tables) MODE=product VM=1 ;;
*) echo "run.sh: unknown item $PART" >&2; exit 2 ;;
esac
mkdir -p "$WORK"
SECRET=$(mktemp -d)
: >"$OUT/checks.tsv"

redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
log() { printf '[%s load %s] %s\n' "$(date -u +%T)" "$(cut -d' ' -f1-3 /proc/loadavg)" "$*" | tee -a "$OUT/run.log"; }

# mrun HANDLE SCRIPT: a shell line as root on `host` (the runner) or `ct:mN`, stdin passed through.
mrun() {
    local h=$1
    case $h in
    host) timeout 300 sudo -H bash -c "$2" ;;
    ct:*) timeout 300 docker exec -i "$FIX_PREFIX-${h#ct:}" bash -c "$2" ;;
    esac
}
guest() {
    case $1 in
    host) mrun host "COR004_RUNNER=1 bash '$HERE/guest.sh' $2" </dev/null ;;
    *) mrun "$1" "bash /opt/cor004/guest.sh $2" </dev/null ;;
    esac
}
put() { mrun "$1" "mkdir -p \$(dirname $3) && cat >$3" <"$2"; }

# ── observations ───────────────────────────────────────────────────────────────────────────────

check() { # PART ITEM WHAT STATUS DETAIL
    local v=false
    [ "$4" = 0 ] && v=true
    printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$v" "$(printf '%s' "$5" | tr '\t\n' '  ' | head -c 700)" >>"$OUT/checks.tsv"
    log "CHECK $v [$1 $2] $3: $(printf '%s' "$5" | tr '\n' ' ' | head -c 300)"
}
# A line for the job summary (check.sh picks lines that start with CHECK or RESULT).
say() { printf '%s\n' "$*" | tee -a "$OUT/run.log"; }

LOAD_WAITED=0
wait_load() {
    [ "$MODE" = product ] || return 0
    local t0=$SECONDS
    while awk '{ exit !($1 >= 8) }' /proc/loadavg; do
        if [ $((LOAD_WAITED + SECONDS - t0)) -ge 600 ]; then
            log "load not below 8 and the 10 minutes of waiting are used up: going on"
            break
        fi
        sleep 30
    done
    LOAD_WAITED=$((LOAD_WAITED + SECONDS - t0))
    log "before a bounded command (waited $((SECONDS - t0)) s, $LOAD_WAITED s in all): $(uptime)"
}

# run_cmd HANDLE LABEL COMMAND STDIN: RC, SECS; stderr in OUT/LABEL.err, stdout in OUT/LABEL.out (redacted)
run_cmd() {
    local t0=$EPOCHREALTIME began
    began=$(date -u +%FT%T.%3NZ)
    printf '%s' "$4" | mrun "$1" "timeout 200 $3" >"$SECRET/$2.out" 2>"$SECRET/$2.err"
    RC=$?
    SECS=$(awk -v a="$t0" -v b="$EPOCHREALTIME" 'BEGIN { printf "%.2f", b - a }')
    redact <"$SECRET/$2.out" >"$OUT/$2.out"
    redact <"$SECRET/$2.err" >"$OUT/$2.err"
    log "$2: \`$3\` on $1, began $began, ended $(date -u +%FT%T.%3NZ), exit $RC after $SECS s, stdout $(wc -c <"$SECRET/$2.out") bytes, stderr: $(tr '\n' '|' <"$OUT/$2.err" | head -c 600)"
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
    check "$1" "$2" "$3 exits 1" $? "exit $RC after $SECS s, stdout $(wc -c <"$SECRET/$3.out") bytes"
    names_item "$2" "$OUT/$3.err"
    check "$1" "$2" "$3 stderr names the item" $? "$(cat "$OUT/$3.err")"
}

# snap HANDLE FILE [left]: the whole snapshot stays private; OUT gets it without /usr/local lines
# (a runner has hundreds of thousands), with their count and digest.
snap() {
    guest "$1" "snap ${3:-}" >"$SECRET/$2"
    {
        grep -v '^/usr/local' "$SECRET/$2"
        echo "## /usr/local: $(grep -c '^/usr/local' "$SECRET/$2") lines, sha256 $(grep '^/usr/local' "$SECRET/$2" | sha256sum | cut -c1-64)"
    } >"$OUT/$2"
}
same_snapshot() { # PART ITEM LABEL
    local d
    d=$(diff "$SECRET/$3.snap-before" "$SECRET/$3.snap-after")
    printf '%s\n' "$d" >"$OUT/$3.snap-diff"
    [ -z "$d" ] && [ -s "$SECRET/$3.snap-before" ]
    check "$1" "$2" "$3 changed nothing on the machine" $? "${d:-$(wc -l <"$SECRET/$3.snap-before") snapshot lines equal}"
}

no_unit_no_cluster() { # PART ITEM HANDLE LABEL
    local units status
    units=$(mrun "$3" 'ls -d /etc/systemd/system/nca* /etc/systemd/system/*.wants/nca* 2>/dev/null; systemctl list-unit-files "nca*" --no-legend' </dev/null)
    [ -z "$units" ]
    check "$1" "$2" "$4: the machine has no unit" $? "${units:-no nca unit}"
    status=$(mrun "$3" 'nca status --json 2>&1; echo "status exit $?"; [ -e /var/lib/nca ] && echo "/var/lib/nca exists" || echo "/var/lib/nca absent"' </dev/null)
    grep -q 'not running' <<<"$status" && grep -q '/var/lib/nca absent' <<<"$status"
    check "$1" "$2" "$4: the machine has no cluster" $? "$status"
}

machine_list() { # HANDLE: id role address state, one line each
    mrun "$1" 'nca --json machines' </dev/null 2>>"$SECRET/list.err" |
        python3 -c 'import json,sys
for m in sorted(json.load(sys.stdin)["items"], key=lambda m: m["id"]): print(m["id"], m["role"], m["address"], m["state"])'
}
invite() { # HANDLE: a worker's join token on stdout
    mrun "$1" 'nca --json machine invite --role worker' </dev/null 2>>"$SECRET/list.err" |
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

journal() { mrun "$1" 'journalctl -u nca --no-pager 2>/dev/null | tail -40' </dev/null | redact >"$OUT/$2.journal"; }

# ── the runner ─────────────────────────────────────────────────────────────────────────────────

host_facts() {
    {
        . /etc/os-release
        echo "$PRETTY_NAME, image ${ImageOS:-?} ${ImageVersion:-?}, kernel $(uname -r) $(uname -m), $(nproc) CPUs"
        echo "virtualisation: $(systemd-detect-virt); $(systemctl --version | head -1)"
        docker version --format 'Docker {{.Server.Version}} API {{.Server.APIVersion}}'
        for m in wireguard br_netfilter nf_tables; do echo "$m: $(modinfo -F filename "$m")"; done
        grep -E "/(wireguard|br_netfilter|nf_tables)\.ko" "/lib/modules/$(uname -r)/modules.builtin" ||
            echo "none of the three is built in"
        sudo grep '^wg ' /sys/kernel/security/apparmor/profiles || echo "no AppArmor profile wg"
        df -h / | tail -1
        command -v nca || echo "no nca before the check"
        for p in wg nft ip; do command -v "$p" || echo "no program $p on the runner image"; done
        ls -d /etc/systemd/system/nca* /var/lib/nca /etc/nca 2>/dev/null || echo "no nca unit or directory before the check"
        uptime
    } >"$OUT/runner-facts.txt" 2>&1
    while IFS= read -r l; do say "CHECK runner: $l"; done <"$OUT/runner-facts.txt"
}

# The programs the daemon runs, which the runner image does not all have: what ci.yml's install smoke
# and the first check's virtual machines install before nca.
provision() {
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l bash -c \
        'apt-get update -q && apt-get install -y -q --no-install-recommends wireguard-tools nftables' >"$OUT/provision.log" 2>&1
    check run runner "premise: wg, nft and ip are on the runner" \
        "$(command -v wg >/dev/null && sudo sh -c 'command -v nft && command -v ip' >/dev/null; echo $?)" \
        "$(grep -E '^(Setting up|wireguard-tools|nftables)' "$OUT/provision.log" | tr '\n' ' ')"
    [ "$VM" = 1 ] || return 0
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l bash -c \
        'apt-get install -y -q --no-install-recommends qemu-system-x86 qemu-utils cloud-image-utils' >"$OUT/provision-qemu.log" 2>&1
    check run runner "premise: QEMU and cloud-localds are on the runner" \
        "$(command -v qemu-system-x86_64 >/dev/null && command -v qemu-img >/dev/null && command -v cloud-localds >/dev/null; echo $?)" \
        "$(qemu-system-x86_64 --version 2>&1 | head -1)"
}

# The first check's `vmjoin` part, ../run.sh as committed: a one-machine cluster on virtual machine `a`
# and `nca join` from virtual machine `b` with a kernel item missing. Ubuntu 24.04 guests (KVM).
vm_part() { # product|control ITEMS
    local mode=$1 items=$2 vmout=$OUT/vm laptop=$HERE/.. golden=$HOME/nca127/live-$FIX_PREFIX/golden rc
    mkdir -p "$vmout" "$HOME/nca127/bin"
    # ../run.sh waits on the laptop's hold; a runner has none.
    printf '#!/bin/sh\nexit 0\n' >"$HOME/nca127/bin/quiet"
    chmod 755 "$HOME/nca127/bin/quiet"
    [ -e /dev/kvm ]
    check vmjoin runner "premise: the runner has /dev/kvm" $? "$(ls -l /dev/kvm 2>&1); $(systemd-detect-virt), $(uname -r), $(df -h --output=avail / | tail -1 | tr -d ' ') free on /"
    [ -e /dev/kvm ] || return 1
    log "== virtual machines: the golden disk: $(uptime)"
    timeout 900 bash "$laptop/run.sh" golden >"$vmout/golden.log" 2>&1
    rc=$?
    cp "$golden/guest-facts.txt" "$vmout/guest-facts.txt" 2>/dev/null
    grep -q 'packages ok' "$vmout/golden.log" && grep -q '^wireguard:' "$vmout/guest-facts.txt"
    check vmjoin runner "premise: the virtual machines' disk is provisioned" $? "exit $rc; $(tr '\n' ' ' <"$vmout/guest-facts.txt" 2>/dev/null) $(tail -c 300 "$vmout/golden.log")"
    log "== virtual machines: $mode, join with $items: $(uptime)"
    PARTS=vmjoin JOIN_ITEMS="$items" timeout 1200 bash "$laptop/run.sh" "$mode" "$BIN" "$vmout" >"$vmout/console.log" 2>&1
    rc=$?
    check vmjoin runner "premise: the virtual machine part ran to its end" "$rc" "exit $rc; $(tail -1 "$vmout/run.log" 2>/dev/null)"
    cat "$vmout/checks.tsv" >>"$OUT/checks.tsv"
    say "CHECK virtual machines: $(tr '\n' ' ' <"$vmout/hosts.txt" 2>/dev/null)"
}

# The product is what record.yml built from this checkout; only docs/ may differ from $PRODUCT.
product_binary() {
    BIN=$ROOT/daemon/target/release/nca
    git -C "$ROOT" cat-file -e "$PRODUCT^{commit}" 2>/dev/null || git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    local other
    other=$(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- . ':!docs') || other="git diff failed"
    [ -z "$other" ]
    check run product "premise: the checkout differs from $PRODUCT in docs/ only" $? "${other:-only docs/ differs}"
    say "CHECK product: checkout $(git -C "$ROOT" rev-parse HEAD), binary sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $("$BIN" version | tr '\n' ' ')"
    say "CHECK product: the shipping binary's sha256 is $SHIPPING_SHA256: $([ "$(sha256sum "$BIN" | cut -d' ' -f1)" = "$SHIPPING_SHA256" ] && echo "the same" || echo "NOT the same")"
}

install_binary() { # FILE
    sudo install -m 0755 "$1" /usr/local/bin/nca
    say "CHECK installed /usr/local/bin/nca: sha256 $(sha256sum /usr/local/bin/nca | cut -d' ' -f1)"
}

# ── part setup: the runner itself ──────────────────────────────────────────────────────────────

part_setup() { # ITEM
    local item=$1 label=setup-$1
    log "== setup on the runner, $item: $(uptime)"
    guest host "break $item" 2>&1 | tee -a "$OUT/run.log"
    premise setup "$item" host missing
    snap host "$label-refused.snap-before"
    run_cmd host "$label-refused" "nca setup" ""
    snap host "$label-refused.snap-after"
    premise setup "$item" host missing
    refusal_checks setup "$item" "$label-refused"
    no_unit_no_cluster setup "$item" host "$label-refused"
    same_snapshot setup "$item" "$label-refused"
    if [ "$MODE" = product ]; then
        guest host "restore $item" 2>&1 | tee -a "$OUT/run.log"
        premise setup "$item" host present
        success_setup setup "$item" host "$label-again" "nca setup"
        journal host "$label"
        say "CHECK setup $item, after the success: $(mrun host 'systemctl is-active nca; nca --json machines' </dev/null 2>&1 | redact | tr '\n' ' ' | head -c 500)"
    else
        # The control was let through: restore first (the purge needs Docker), then take it away again.
        journal host "$label"
        guest host "restore $item" >>"$OUT/run.log" 2>&1
    fi
    purge_runner "$item"
}

purge_runner() { # ITEM
    mrun host 'if ls /etc/systemd/system/nca* >/dev/null 2>&1 || [ -e /var/lib/nca ]; then timeout 200 nca uninstall --purge; else echo "nothing to uninstall"; fi' </dev/null 2>&1 |
        redact >>"$OUT/run.log"
    local left
    left=$(mrun host 'ls -d /etc/systemd/system/nca* /var/lib/nca /etc/nca 2>/dev/null' </dev/null)
    [ -z "$left" ]
    check cleanup "$1" "premise: the runner has no nca left" $? "${left:-nothing left}"
}

# ── part join: the fourth machine of a cluster of three controllers, machine containers ─────────

cluster_up() {
    mkdir -p "$SECRET/shim"
    # The fixture's guard of the laptop's Windows disk has nothing to read on a runner.
    printf '#!/bin/sh\nfor a; do [ "$a" = /mnt/c ] && { printf "Avail\\n100G\\n"; exit 0; }; done\nexec /usr/bin/df "$@"\n' >"$SECRET/shim/df"
    chmod 755 "$SECRET/shim/df"
    log "== join: three controllers (cluster.sh up): $(uptime)"
    PATH=$SECRET/shim:$PATH bash "$SHARED/cluster.sh" up --binary "$BIN" --controllers 3 --workers 0 2>&1 | redact | tee -a "$OUT/run.log"
    [ "${PIPESTATUS[0]}" = 0 ] || { check join cluster "premise: the cluster formed" 1 "cluster.sh up failed"; return 1; }
}
cluster_add() { # mN
    PATH=$SECRET/shim:$PATH bash "$SHARED/cluster.sh" add 2>&1 | redact | tee -a "$OUT/run.log"
    put "ct:$1" "$HERE/guest.sh" /opt/cor004/guest.sh
    put "ct:$1" "$HERE/apiproxy.pl" /opt/cor004/apiproxy.pl
    say "CHECK join machine $1: $(mrun "ct:$1" 'echo "container, kernel $(uname -r), $(sha256sum /usr/local/bin/nca | cut -d" " -f1), Docker $(docker version --format "{{.Server.Version}} API {{.Server.APIVersion}}")"' </dev/null)"
}
cluster_down() {
    local m
    for m in $(docker ps --format '{{.Names}}' | grep -E "^$FIX_PREFIX-m[0-9]+$"); do
        timeout 60 docker exec "$m" journalctl -u nca --no-pager -n 300 2>&1 | redact >"$OUT/$m.journal"
    done
    redact <"$WORK/fixture.log" >"$OUT/fixture.log" 2>/dev/null
    bash "$SHARED/cluster.sh" down 2>&1 | tee -a "$OUT/run.log"
}

ct_refused_join() { # PART ITEM MACHINE LABEL TOKEN COMMAND [left]
    local before after m=ct:$3
    before=$(machine_list ct:m1)
    snap "$m" "$4.snap-before" "${7:-}"
    run_cmd "$m" "$4" "$6" "$5"
    snap "$m" "$4.snap-after" "${7:-}"
    premise "$1" "$2" "$m" missing
    refusal_checks "$1" "$2" "$4"
    sleep 3
    after=$(machine_list ct:m1)
    [ -n "$before" ] && [ "$before" = "$after" ]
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

join_item() { # ITEM MACHINE
    local item=$1 m=$2 label=join-$1 token cmd
    log "== ct join, $item, $m: $(uptime)"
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
        journal "ct:$m" "$label"
        guest "ct:$m" "restore $item" >>"$OUT/run.log" 2>&1
        log "control, $m leaves: $(mrun "ct:$m" 'nca machine leave 2>&1' </dev/null | redact)"
    fi
}

# The first check's addition: a machine that left keeps its daemon, and the daemon does the check.
join_left() {
    local token cmd st before after
    log "== ct left: m4 leaves the cluster and keeps its daemon"
    # A machine just joined may not have its authorization to leave yet: ask again, at most 60 s.
    local left=1 t0=$SECONDS
    while :; do
        st=$(mrun ct:m4 'nca machine leave 2>&1' </dev/null)
        left=$?
        log "leave: exit $left: $(redact <<<"$st")"
        [ "$left" = 0 ] && break
        [ $((SECONDS - t0)) -lt 60 ] || break
        sleep 2
    done
    check left docker_stopped "premise: m4 left the cluster" "$left" "$(redact <<<"$st"), $((SECONDS - t0)) s after the first try"
    for _ in $(seq 60); do
        mrun ct:m4 'nca --json status 2>/dev/null' </dev/null | grep -qE '"initialised": ?false' && break
        sleep 2
    done
    sleep 5
    st=$(mrun ct:m4 'echo "unit $(systemctl is-active nca)"; nca --json status' </dev/null 2>&1 | redact)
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
    before=$(machine_list ct:m1)
    snap ct:m4 left-setup-refused.snap-before left
    run_cmd ct:m4 left-setup-refused "nca setup" ""
    snap ct:m4 left-setup-refused.snap-after left
    premise left docker_stopped ct:m4 missing
    refusal_checks left docker_stopped left-setup-refused
    in_no_cluster ct:m4
    check left docker_stopped "left-setup-refused: m4 has no cluster" $? "$(mrun ct:m4 'nca --json status 2>&1' </dev/null | redact)"
    after=$(machine_list ct:m1)
    [ "$before" = "$after" ]
    check left docker_stopped "left-setup-refused: the machine list is unchanged" $? "before: $before / after: $after"
    same_snapshot left docker_stopped left-setup-refused
    guest ct:m4 "restore docker_stopped" 2>&1 | tee -a "$OUT/run.log"
    premise left docker_stopped ct:m4 present
    ct_join_again left docker_stopped m4 left-join-again "$token" "$cmd"
    journal ct:m4 left
}

# Why the control job could not unload nf_tables after its other items: can it be unloaded after one
# `nca setup` and `nca uninstall --purge` on this host? Written down, not counted.
diagnose_nf() {
    log "== diagnosis: nca setup, purge, then take nf_tables away"
    run_cmd host diag-setup "nca setup" ""
    sleep 10
    mrun host 'nca uninstall --purge' </dev/null 2>&1 | redact >>"$OUT/run.log"
    sleep 10
    {
        echo "## after the purge"
        guest host "break nf_tables"
        echo "state: $(guest host "state nf_tables")"
        echo "## modules"
        mrun host 'lsmod | grep -E "^(nf|nft|xt)_"' </dev/null
        echo "## network namespaces and their nftables tables"
        mrun host 'lsns -t net -n -o PID,NPROCS,COMMAND; for p in $(lsns -t net -n -o PID); do echo "-- netns of pid $p"; nsenter -t $p -n nft list tables; done' </dev/null
        guest host "restore nf_tables"
    } >"$OUT/diagnosis.txt" 2>&1
    while IFS= read -r l; do say "CHECK diagnosis: $l"; done < <(grep -E "^(loaded|state|nf_tables )|could not" "$OUT/diagnosis.txt" | cut -c1-300)
}

# ── the control build ──────────────────────────────────────────────────────────────────────────

build_control() {
    local wt=${RUNNER_TEMP:?}/control-src t0=$SECONDS
    git -C "$ROOT" worktree add -q --detach "$wt" HEAD || return 1
    git -C "$wt" apply "$HERE/control.patch" || return 1
    say "CHECK control patch applied: $(git -C "$wt" diff --stat | tail -1)"
    (cd "$wt/daemon" && CARGO_TARGET_DIR=$ROOT/daemon/target cargo build --release --locked) >"$SECRET/control-build.log" 2>&1 ||
        { tail -30 "$SECRET/control-build.log"; return 1; }
    tail -5 "$SECRET/control-build.log" >"$OUT/control-build.log"
    install -m 0755 "$ROOT/daemon/target/release/nca" "$RUNNER_TEMP/nca-control"
    BIN=$RUNNER_TEMP/nca-control
    say "CHECK control build: $((SECONDS - t0)) s, sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $("$BIN" version | tr '\n' ' ')"
}

# ───────────────────────────────────────────────────────────────────────────────────────────────

log "start: COR-004 runner, part $PART, scripts at $(git -C "$ROOT" rev-parse --short HEAD); $(uptime)"
host_facts
provision
product_binary

if [ "$MODE" = product ]; then
    install_binary "$BIN"
    part_setup "$PART"
    case $PART in
    docker_stopped | docker_api)
        if cluster_up; then
            cluster_add m4
            join_item "$PART" m4
            [ "$PART" != docker_stopped ] || join_left
        fi
        cluster_down
        ;;
    *) vm_part product "$PART" ;;
    esac
else
    if ! build_control; then
        check run control "premise: the control build exists" 1 "build failed"
        exit 1
    fi
    if [ "$PART" = control_nf ]; then
        install_binary "$BIN"
        part_setup nf_tables
        diagnose_nf
    elif [ "$PART" = control_vm ]; then
        vm_part control "$KERNEL_ITEMS"
    else
        # Join first: the last item of the setup part leaves the runner's Docker without its firewall
        # rules, which the fixture's networks need.
        if cluster_up; then
            cluster_add m4
            join_item docker_stopped m4
            cluster_add m5
            join_item docker_api m5
        fi
        cluster_down
        install_binary "$BIN"
        for item in $ITEMS; do part_setup "$item"; done
    fi
fi

rm -rf "$SECRET"
T=$(awk -F'\t' '$4 == "true"' "$OUT/checks.tsv" | wc -l)
F=$(awk -F'\t' '$4 == "false"' "$OUT/checks.tsv" | wc -l)
while IFS=$'\t' read -r p i w v d; do say "RESULT $v [$p $i] $w: ${d:0:450}"; done <"$OUT/checks.tsv"
say "RESULT SUMMARY part $PART ($MODE): $T observations true, $F false; $(uptime)"
log "end: $(uptime)"
[ "$MODE" = control ] || [ "$F" = 0 ]
