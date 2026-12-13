#!/usr/bin/env bash
# VDEP-001 candidate run, in stages. From the repository root in WSL:
#
#   export NCA_BIN=$HOME/nca120p/bin/nca-1.2.0 LIVE_PREFIX=nca-p001 LIVE_SUBNET_PREFIX=172.31.201
#   bash docs/testing/1.2.0/daemon/helpers/coordination/VDEP-001/run.sh \
#        prepare enroll declare failover killfailover versions invites final
#   bash docs/testing/1.2.0/daemon/helpers/coordination/VDEP-001/run.sh cleanup
#
# Fixture, enrollment commands and the existing failover.sh come from the shared and earlier
# helpers. The invite, 1.1 peer, peer-listener and join probes are new. Join tokens and keys stay
# in $WORK/tokens (outside the repository); every output file is passed through redact.py.
set -euo pipefail

HERE_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=docs/testing/1.2.0/daemon/helpers/coordination/VDEP-001/common.sh
source "$HERE_DIR/common.sh"
RESULTS=$OUT/results.txt
BIN_11=${NCA_BIN_11:-$HOME/nca120p/bin/nca-1.1}
PROBE="python3 $TEST_DIR/peer_probe.py"

record() { printf '%s %s\n' "$1" "$2" | tee -a "$RESULTS"; }

# attempt LABEL MACHINE PEER TOKENFILE [join flags...]: a real `nca join` on MACHINE against PEER's
# TLS port; stores its exit code and output (no token appears in either). Returns its exit code.
attempt() {
    local label=$1 machine=$2 peer=$3 file=$4 rc=0 out
    shift 4
    out=$(MX_TIMEOUT=${JOIN_TIMEOUT:-180} mx "$machine" nca --json join --peer "$(ip_of "$peer"):7400" \
        --token-stdin --advertise "$(ip_of "$machine"):7400" "$@" <"$file" 2>&1) || rc=$?
    {
        printf '%s attempt %s: nca join on %s via %s (%s), exit code %s\n' "$(stamp)" "$label" "$machine" "$peer" "$(ip_of "$peer")" "$rc"
        printf '%s\n' "$out" | redact
    } | tee "$OUT/attempt-$label.txt"
    return "$rc"
}

# members LABEL: one line per controller that answers (ID, voters, leader, quorum, machines) and the raft roles.
members() {
    local label=$1 m s
    for m in m1 m2 m4; do
        if s=$(nca_on "$m" cluster status 2>/dev/null); then
            printf '%s %s %s\n' "$label" "$m" "$(printf '%s' "$s" | python3 -c 'import json,sys; s=json.load(sys.stdin); print("id", s["id"], "voters", ",".join(s["voter_ids"]), "leader", s["leader_id"], "quorum", s["quorum_available"], "machines", s["machine_count"])')"
        else
            printf '%s %s unreachable\n' "$label" "$m"
        fi
    done | tee -a "$OUT/membership-trace.txt"
    printf '%s raft roles (machines on m1): %s\n' "$label" "$(nca_on m1 machines 2>/dev/null | python3 -c 'import json,sys; print(" ".join(m["id"][-1]+"="+m["role"]+"/"+str(m.get("raft_role")) for m in json.load(sys.stdin)["items"]))')" |
        tee -a "$OUT/membership-trace.txt"
}

voters_are() { nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx "$1"; }
machines_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(0 if len(i)==int(sys.argv[1]) and all(m["state"]=="active" for m in i) else 1)' "$1"
}

# PREV is the label of the last snapshot; check_unchanged LABEL takes a new snapshot and compares it
# with PREV (the rejection left membership, invite uses and declarations alone).
PREV=
take() { snap "$1"; PREV=$1; }
check_unchanged() {
    local label=$1 previous=$PREV mode=${2:---compare}
    snap "$label"
    if same "$previous" "$label" "$mode" >"$OUT/compare-$previous-to-$label.txt"; then
        record PASS "unchanged membership, invite uses and declarations after: $label"
    else
        record FAIL "state changed after: $label (see compare-$previous-to-$label.txt)"
    fi
    PREV=$label
}

# refused LABEL EXPECTED_TEXT MACHINE PEER TOKENFILE [flags]: the join must fail with EXPECTED_TEXT.
refused() {
    local label=$1 expected=$2 rc=0
    shift 2
    attempt "$label" "$@" >/dev/null || rc=$?
    if [ "$rc" -ne 0 ] && grep -q -- "$expected" "$OUT/attempt-$label.txt"; then
        record PASS "explicit refusal ($expected): $label"
    else
        record FAIL "no explicit refusal ($expected, exit $rc): $label"
    fi
}

# probe_join LABEL TARGET TOKENFILE CASE EXPECT_STATUS EXPECT_ERROR
probe_join() {
    local label=$1 line
    line=$($PROBE join "$2" "$3" "$4")
    printf '%s\n' "$line" | tee -a "$OUT/probes-join.jsonl"
    if python3 -c 'import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d["status"]==int(sys.argv[2]) and (d["error"] or "")==sys.argv[3] else 1)' "$line" "$5" "$6"; then
        record PASS "$label -> $5 ${6:-served}"
    else
        record FAIL "$label (wanted $5 $6)"
    fi
}

start_extra() {
    local m
    for m in "$@"; do
        local MACHINES
        MACHINES=("$m")
        start_machines
        wait_until 90 "inner docker on $m" inner_docker_up "$m"
        case $m in
            m5) docker cp "$BIN_11" "$(ctr "$m"):/usr/local/bin/nca" ;;
            *) docker cp "$WORK/nca" "$(ctr "$m"):/usr/local/bin/nca" ;;
        esac
        mx "$m" nca install >>"$LOG"
        wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock
        printf '%s %s runs %s\n' "$(stamp)" "$m" "$(mx "$m" nca --version)" | tee -a "$OUT/run.log"
    done
}

stage_prepare() { prepare; }

# Init of one voter, then joins through the leader and through a (learner) controller.
stage_enroll() {
    local m token_id leader follower
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    sha256sum "$WORK/nca" | tee "$OUT/candidate.sha256"
    "$WORK/nca" --version | tee -a "$OUT/candidate.sha256"
    for m in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$m"):/usr/local/bin/nca"
        mx "$m" nca install >>"$LOG"
        wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock
    done
    : >"$OUT/membership-trace.txt"
    say "init m1"
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" >"$WORK/init.raw"
    python3 "$HERE/lj.py" get api_key <"$WORK/init.raw" >"$KEY_FILE"
    redact <"$WORK/init.raw" >"$OUT/init.json"
    wait_until 30 "m1 sole voter" voters_are 1
    members "after-init"
    leader=$(leader_of); say "leader after init: $leader"
    token_id=$(VIA=$leader issue controller m2-controller)
    say "m2 joins as controller through leader $leader with invite $token_id"
    attempt join-m2 m2 "$leader" "$TOKENS/m2-controller" --ingress
    members "after-m2"
    token_id=$(VIA=$leader issue worker m3-worker)
    say "m3 joins as worker through leader $leader with invite $token_id"
    attempt join-m3 m3 "$leader" "$TOKENS/m3-worker"
    members "after-m3"
    # The leader keeps one voter and a learner standby until the fourth machine enrols (observed:
    # the voters grow when m4 registers). m2 is a learner here and relays the join to the leader.
    follower=$(follower_of "$leader")
    token_id=$(VIA=$follower issue controller m4-controller)
    say "m4 joins as controller through $follower (a learner that relays to leader $leader) with invite $token_id"
    attempt join-m4 m4 "$follower" "$TOKENS/m4-controller"
    wait_until 120 "three voters and four active machines" active
    members "after-m4"
    for m in m1 m2 m4; do nca_on "$m" cluster status | redact >"$OUT/cluster-$m-after-enroll.json"; done
    nca_on m1 machines | redact >"$OUT/machines-after-enroll.json"
    nca_on m3 status 2>/dev/null | redact >"$OUT/worker-m3-status.json" || true
    if [ "$(nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids)" = 3 ] &&
        [ "$(nca_on m1 machines | python3 -c 'import json,sys; print(sum(m["role"]=="worker" for m in json.load(sys.stdin)["items"]))')" = 1 ]; then
        record PASS "init created one voter; joins gave exactly three voters and one worker with one cluster ID"
    else
        record FAIL "enrollment did not end with three voters and one worker"
    fi
}

# Two declarations that every later rejection must leave alone.
stage_declare() {
    local app
    for app in decl-a decl-b; do
        printf '{"resources":[{"kind":"app","spec":{"id":"%s","image":"%s/live/busybox:stable","scale":0,"labels":{"owner":"vdep001"}}}]}\n' \
            "$app" "$REGISTRY" | mx m1 sh -ec "cat > /tmp/$app.json"
        nca_on m1 deploy -f "/tmp/$app.json" | redact >"$OUT/deploy-$app.json"
        nca_on m1 app get "$app" | redact >"$OUT/declaration-$app.json"
    done
    take baseline
    python3 "$TEST_DIR/snapshot_join.py" --describe "$OUT/snap-baseline.json" | tee "$OUT/baseline-summary.txt"
}

# start_sampler FILE / stop_sampler: every 0.5 s the cluster status of m1, m2, m4 with a ms timestamp.
start_sampler() {
    (
        while :; do
            for m in m1 m2 m4; do
                t=$(now_ms)
                s=$(timeout 8 docker exec "$(ctr "$m")" nca --json cluster status 2>/dev/null | tr -d '\n ' || true)
                case $s in *voter_ids*) ;; *) s= ;; esac
                printf '%s %s %s\n' "$t" "$m" "${s:-unreachable}"
            done
            sleep 0.5
        done
    ) >"$1" 2>/dev/null &
    SAMPLER=$!
}
stop_sampler() {
    kill "$SAMPLER" 2>/dev/null || true
    wait "$SAMPLER" 2>/dev/null || true
}

stamp_lines() { while IFS= read -r line; do printf '%s %s\n' "$(now_ms)" "$line"; done; }

# The existing failover.sh, unchanged, with a membership sampler and timestamps around it.
stage_failover() {
    local rc=0 old leader line t_end took t_restart t_kill
    old=$(nca_on m1 cluster status | python3 "$HERE/lj.py" get leader_id)
    leader=m${old: -1}
    take pre-failover
    start_sampler "$OUT/failover-sampler.txt"
    set +e
    bash "$TEST_DIR/failover.sh" 2>&1 | stamp_lines >"$OUT/failover.txt"
    rc=${PIPESTATUS[0]}
    set -e
    stop_sampler
    if [ "$rc" -ne 0 ]; then record FAIL "failover.sh exit $rc"; return 0; fi
    record PASS "failover.sh (socket 410s, TLS 410s, leader $leader stopped, write via survivor, restart) exit 0"
    line=$(grep 'observed the survivor write' "$OUT/failover.txt")
    t_end=${line%% *}
    took=$(printf '%s' "$line" | sed -n 's/.* in \([0-9]*\)ms after restart.*/\1/p')
    t_restart=$((t_end - took))
    t_kill=$(awk -v m="$leader" '$2==m && $3=="unreachable" {print $1; exit}' "$OUT/failover-sampler.txt")
    if python3 "$TEST_DIR/convergence.py" "$OUT/failover-sampler.txt" "${t_kill:-$t_restart}" "$t_restart" "$old" | tee "$OUT/failover-convergence.json"; then
        record PASS "failover.sh: all three controllers agree within 60 s of the restart"
    else
        record FAIL "failover.sh: convergence after restart"
    fi
    members "after-failover"
}

# A second leader loss with SIGKILL (no clean shutdown), held down, then restarted and timed.
stage_killfailover() {
    local old leader survivor app t_kill t_back
    old=$(nca_on m1 cluster status | python3 "$HERE/lj.py" get leader_id)
    leader=m${old: -1}
    case $leader in m1) survivor=m2 ;; *) survivor=m1 ;; esac
    app=killed-leader-$(date +%s)
    take pre-kill
    start_sampler "$OUT/kill-sampler.txt"
    members "before-kill"
    {
        local t0 t1
        t0=$(now_ms)
        say "SIGKILL the leader $leader and keep it down (the unit restarts on failure, so it is stopped right after)"
        mx "$leader" systemctl kill -s SIGKILL nca
        mx "$leader" systemctl stop nca
        printf 'leader %s unit state: %s\n' "$leader" "$(mx "$leader" systemctl is-active nca || true)"
        new_leader() {
            nca_on "$survivor" cluster status |
                python3 -c 'import json,sys; s=json.load(sys.stdin); assert s["quorum_available"] and s["leader_id"] and s["leader_id"] != sys.argv[1]' "$old"
        }
        wait_until 30 "new leader visible through $survivor" new_leader
        printf 'new leader visible through %s %s ms after the kill command\n' "$survivor" "$(($(now_ms) - t0))"
        printf '{"resources":[{"kind":"app","spec":{"id":"%s","image":"%s/live/busybox:stable","scale":0}}]}\n' "$app" "$REGISTRY" |
            mx "$survivor" sh -ec 'cat > /tmp/kill-write.json'
        nca_on "$survivor" deploy -f /tmp/kill-write.json | redact
        nca_on "$survivor" app get "$app" | redact
        t1=$(now_ms)
        mx "$leader" systemctl start nca
        wait_until 60 "restarted controller sees the committed app" nca_on "$leader" app get "$app"
        printf 'restarted %s read the survivor write %s ms after the restart command\n' "$leader" "$(($(now_ms) - t1))"
        members "after-kill-restart"
        nca_on "$survivor" app remove "$app" | redact
    } 2>&1 | tee "$OUT/kill-failover.txt"
    stop_sampler
    t_kill=$(awk -v m="$leader" '$2==m && $3=="unreachable" {print $1; exit}' "$OUT/kill-sampler.txt")
    t_back=$(awk -v m="$leader" -v k="${t_kill:-0}" '$2==m && $1>k && $3!="unreachable" {print $1; exit}' "$OUT/kill-sampler.txt")
    if python3 "$TEST_DIR/convergence.py" "$OUT/kill-sampler.txt" "${t_kill:-0}" "${t_back:-0}" "$old" | tee "$OUT/kill-convergence.json"; then
        record PASS "SIGKILL of leader $leader: all three controllers agree within 60 s of the daemon answering again"
    else
        record FAIL "SIGKILL of leader $leader: convergence"
    fi
    snap post-kill
    if python3 "$TEST_DIR/snapshot_join.py" --members "$OUT/snap-pre-kill.json" "$OUT/snap-post-kill.json" | tee "$OUT/compare-pre-kill-to-post-kill.txt"; then
        record PASS "SIGKILL of leader $leader: same cluster ID, voters and machines after restart"
    else
        record FAIL "SIGKILL of leader $leader changed membership"
    fi
    PREV=post-kill
}

# Socket, TLS and peer-listener rejection of incompatible versions, with unchanged state.
stage_versions() {
    local m path output hv
    umask 077
    take versions-before
    : >"$OUT/probes-socket.txt"
    for m in m1 m2 m4; do
        for path in /v2/deploy /v3/deploy; do
            for hv in 2 4 abc; do
                output=$(mx "$m" curl -sS -w '\n%{http_code}' --unix-socket /run/nca/nca.sock \
                    -X POST -H "X-NCA-API-Version: $hv" -d '{}' "http://localhost$path")
                printf '%s socket POST %s X-NCA-API-Version %s: %s %s\n' "$m" "$path" "$hv" "$(printf '%s\n' "$output" | tail -n 1)" \
                    "$(printf '%s\n' "$output" | head -n -1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["error"]["code"])')" | tee -a "$OUT/probes-socket.txt"
            done
        done
        output=$(mx "$m" curl -sS -w '\n%{http_code}' --unix-socket /run/nca/nca.sock -H 'X-NCA-API-Version: 4' http://localhost/v3/cluster/status)
        printf '%s socket GET /v3/cluster/status X-NCA-API-Version 4: %s\n' "$m" "$(printf '%s\n' "$output" | tail -n 1)" | tee -a "$OUT/probes-socket.txt"
        output=$(mx "$m" curl -sS -w '\n%{http_code}' --unix-socket /run/nca/nca.sock -H 'X-NCA-API-Version: 3' http://localhost/v3/cluster/status)
        printf '%s socket GET /v3/cluster/status X-NCA-API-Version 3 (control): %s\n' "$m" "$(printf '%s\n' "$output" | tail -n 1)" | tee -a "$OUT/probes-socket.txt"
    done
    if [ "$(grep -c ' 410 incompatible_api$' "$OUT/probes-socket.txt")" = 18 ] &&
        [ "$(grep -c '(control): 200$' "$OUT/probes-socket.txt")" = 3 ] &&
        [ "$(grep -c 'X-NCA-API-Version 4: 410$' "$OUT/probes-socket.txt")" = 3 ]; then
        record PASS "controller socket: 18 refused writes and 3 refused reads with 410 on m1 m2 m4, 3 matching-header controls served"
    else
        record FAIL "controller socket probes"
    fi
    if client m1 python3 - <"$TEST_DIR/versions.py" | tee "$OUT/probes-tls-v2.txt" &&
        client m1 python3 - <"$TEST_DIR/versions_extra.py" | tee "$OUT/probes-tls-headers.jsonl"; then
        record PASS "TLS listener: v2 paths and mismatched version headers refused with 410 on m1 m2 m4, matching header served"
    else
        record FAIL "TLS probes"
    fi
    # Peer listener with the machine certificate of m1 (identity in its local database).
    for f in cert key; do
        mx m1 sqlite3 /var/lib/nca/local.db "select cast(value as text) from identity where key='$f.pem'" >"$WORK/m1-$f.pem"
    done
    if $PROBE peer "$WORK/m1-cert.pem" "$WORK/m1-key.pem" "$(ip_of m2):7400,$(ip_of m4):7400" | tee "$OUT/probes-peer.jsonl"; then
        record PASS "peer listener (m2, m4): missing, 1.1.0, 1.3.0, 2.0.0 daemon versions refused for ping, propose and raft; relayed v2 and API-2 paths refused; 1.2.0 controls reach their handlers"
    else
        record FAIL "peer listener probes"
    fi
    rm -f "$WORK/m1-cert.pem" "$WORK/m1-key.pem"
    check_unchanged versions-after
}

# Invites: expired, replayed, wrong role, incompatible versions, a 1.1 peer; then the controls.
stage_invites() {
    local leader follower ex_w ex_c id_w id_c t
    leader=$(leader_of); follower=$(follower_of "$leader")
    say "invites through leader $leader and follower $follower"
    start_extra m5 m6
    # A. expired
    VIA=$leader; ex_w=$(issue worker expired-worker --expires-in 40s)
    VIA=$follower; ex_c=$(issue controller expired-controller --expires-in 40s)
    take expired-before
    t=$(python3 -c 'import json,sys; print(max(json.load(open(f))["expires_at"] for f in sys.argv[1:]))' "$OUT/invite-expired-worker.json" "$OUT/invite-expired-controller.json")
    while [ "$(now_ms)" -le $((t + 1500)) ]; do sleep 1; done
    say "invites $ex_w and $ex_c are now past their expiry ($t ms)"
    # Expired invites drop out of GET /v3/tokens; the raw rows keep their remaining uses.
    nca_on m1 token list | python3 -c 'import json,sys; print("invites still listed by GET /v3/tokens:", [x["id"] for x in json.load(sys.stdin)["items"] if x["id"] in sys.argv[1:]])' "$ex_w" "$ex_c" | tee "$OUT/expired-invites-listed.txt"
    check_unchanged expired-pre --compare-without-api-inventory
    refused expired-worker-via-leader "join token expired" m6 "$leader" "$TOKENS/expired-worker"
    check_unchanged after-expired-worker
    refused expired-controller-via-follower "join token expired" m6 "$follower" "$TOKENS/expired-controller"
    check_unchanged after-expired-controller
    # B. replayed: used-up enrollment invites presented by a new install
    refused replay-m2-controller-via-leader "no uses left" m6 "$leader" "$TOKENS/m2-controller"
    check_unchanged after-replay-1
    refused replay-m3-worker-via-follower "no uses left" m6 "$follower" "$TOKENS/m3-worker"
    check_unchanged after-replay-2
    refused replay-m4-controller-via-follower "no uses left" m6 "$follower" "$TOKENS/m4-controller"
    check_unchanged after-replay-3
    # C. wrong role: fresh invites that stay unused until the controls
    VIA=$leader; id_w=$(issue worker worker-two-uses --max-uses 2 --expires-in 30m)
    VIA=$follower; id_c=$(issue controller controller-one-use --expires-in 30m)
    mx "$leader" nca token create --scope read 2>/dev/null >"$TOKENS/readkey"
    mx "$leader" nca token create --scope infrastructure 2>/dev/null >"$TOKENS/infrakey"
    cp "$KEY_FILE" "$TOKENS/adminkey"
    take wrong-role-before
    say "worker invite $id_w (2 uses), controller invite $id_c (1 use)"
    : >"$OUT/probes-join.jsonl"
    probe_join "worker invite asking for role controller via leader" "$(ip_of "$leader"):7400" "$TOKENS/worker-two-uses" role=controller 403 forbidden
    check_unchanged after-wrong-role-1
    probe_join "controller invite asking for role worker via follower" "$(ip_of "$follower"):7400" "$TOKENS/controller-one-use" role=worker 403 forbidden
    check_unchanged after-wrong-role-2
    probe_join "worker invite asking for role controller via follower" "$(ip_of "$follower"):7400" "$TOKENS/worker-two-uses" role=controller 403 forbidden
    check_unchanged after-wrong-role-3
    probe_join "controller invite asking for role worker via leader" "$(ip_of "$leader"):7400" "$TOKENS/controller-one-use" role=worker 403 forbidden
    check_unchanged after-wrong-role-4
    probe_join "admin API key as join credential via leader" "$(ip_of "$leader"):7400" "$TOKENS/adminkey" "" 403 forbidden
    check_unchanged after-wrong-role-5
    probe_join "read API key as join credential via follower" "$(ip_of "$follower"):7400" "$TOKENS/readkey" "" 403 forbidden
    check_unchanged after-wrong-role-6
    probe_join "infrastructure API key as join credential via leader" "$(ip_of "$leader"):7400" "$TOKENS/infrakey" "" 403 forbidden
    check_unchanged after-wrong-role-7
    printf 'not-a-token\n' >"$TOKENS/garbage"
    probe_join "malformed credential via follower" "$(ip_of "$follower"):7400" "$TOKENS/garbage" "" 401 unauthenticated
    check_unchanged after-wrong-role-8
    probe_join "control: worker invite asking for role worker passes the role check (stops at the empty CSR)" "$(ip_of "$leader"):7400" "$TOKENS/worker-two-uses" role=worker 400 invalid
    check_unchanged after-role-control
    # D. incompatible versions at the join endpoint
    probe_join "worker invite, daemon version header 1.1.0 via leader" "$(ip_of "$leader"):7400" "$TOKENS/worker-two-uses" daemon-header=1.1.0 410 incompatible_api
    check_unchanged after-join-version-1
    probe_join "worker invite, no daemon version header via follower" "$(ip_of "$follower"):7400" "$TOKENS/worker-two-uses" daemon-header=none 410 incompatible_api
    check_unchanged after-join-version-2
    probe_join "worker invite, body daemon_version 1.1.0 via leader" "$(ip_of "$leader"):7400" "$TOKENS/worker-two-uses" body-version=1.1.0 410 incompatible_api
    check_unchanged after-join-version-3
    probe_join "controller invite, daemon version header 1.1.0 via follower" "$(ip_of "$follower"):7400" "$TOKENS/controller-one-use" daemon-header=1.1.0 410 incompatible_api
    check_unchanged after-join-version-4
    probe_join "worker invite, API version header 2 via leader" "$(ip_of "$leader"):7400" "$TOKENS/worker-two-uses" api-version=2 410 incompatible_api
    check_unchanged after-join-version-5
    # E. a real 1.1 daemon on m5
    refused peer-1.1-controller-invite-via-follower "incompatible_api" m5 "$follower" "$TOKENS/controller-one-use"
    check_unchanged after-1.1-peer-1
    refused peer-1.1-worker-invite-via-leader "incompatible_api" m5 "$leader" "$TOKENS/worker-two-uses"
    check_unchanged after-1.1-peer-2
    refused peer-1.1-worker-invite-via-follower "incompatible_api" m5 "$follower" "$TOKENS/worker-two-uses"
    check_unchanged after-1.1-peer-3
    mx m5 nca --json status | redact | tee "$OUT/peer-1.1-status.json" || true
    # F. controls: the same unused invites admit machines of the intended role
    say "control: m6 (1.2.0) joins with worker invite $id_w through follower $follower"
    attempt control-worker m6 "$follower" "$TOKENS/worker-two-uses"
    wait_until 90 "five active machines" machines_active 5
    snap after-worker-control
    if python3 "$TEST_DIR/snapshot_join.py" --joined "$OUT/snap-$PREV.json" "$OUT/snap-after-worker-control.json" "$id_w" worker | tee "$OUT/compare-worker-control.txt"; then
        record PASS "control: unused worker invite $id_w admitted exactly one worker and lost exactly one use (2 to 1)"
    else
        record FAIL "control: worker invite"
    fi
    PREV=after-worker-control
    start_extra m7
    say "control: m7 (1.2.0) joins with controller invite $id_c through leader $leader"
    attempt control-controller m7 "$leader" "$TOKENS/controller-one-use"
    wait_until 90 "six active machines" machines_active 6
    snap after-controller-control
    if python3 "$TEST_DIR/snapshot_join.py" --joined "$OUT/snap-$PREV.json" "$OUT/snap-after-controller-control.json" "$id_c" controller | tee "$OUT/compare-controller-control.txt"; then
        record PASS "control: unused controller invite $id_c admitted exactly one controller and lost exactly one use (1 to 0)"
    else
        record FAIL "control: controller invite"
    fi
    PREV=after-controller-control
    members "after-controls"
}

stage_final() {
    take final
    python3 "$TEST_DIR/snapshot_join.py" --describe "$OUT/snap-final.json" | tee "$OUT/final-summary.txt"
    printf 'PASS lines: %s\n' "$(grep -c '^PASS' "$RESULTS")" | tee -a "$OUT/final-summary.txt"
    grep '^FAIL' "$RESULTS" | tee -a "$OUT/final-summary.txt" || echo "no FAIL lines" | tee -a "$OUT/final-summary.txt"
}

# Re-evaluate every stored before/after comparison with the final comparator (offline, from the
# stored snapshots). Needed once: the first comparator also compared the worker's cached leader hint.
stage_recheck() {
    if python3 "$TEST_DIR/snapshot_join.py" --recheck "$OUT" | tee "$OUT/recheck.txt"; then
        record PASS "recheck of every stored before/after comparison with the final comparator: all unchanged"
    else
        record FAIL "recheck found a changed comparison"
    fi
}

stage_cleanup() {
    local m
    for m in m7 m6 m5; do
        docker rm -f "$(ctr "$m")" >/dev/null 2>&1 || true
        docker volume rm "$(ctr "$m")-docker" "$(ctr "$m")-data" >/dev/null 2>&1 || true
    done
    clean
    rm -rf "$WORK"
}

for stage in "$@"; do
    say "=== stage $stage"
    "stage_$stage"
done
