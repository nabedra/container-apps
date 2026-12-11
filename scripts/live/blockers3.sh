#!/usr/bin/env bash
# Third set of live checks: what the wave-10 fixes (decisions 46, 50, 55, 56, 66, 71, the DNS truncation of
# net/dns.rs) can only show on real machines. The same style as blockers2.sh, one verdict line per criterion:
#
#   PASS <record id> <criterion and what was measured>
#   FAIL <record id> <what was measured>
#   NOTE <record id> <what this run does not show>
#
# A verdict line is printed only by a comparison made in this script; a measurement that came back empty is a
# FAIL. Exit status is the number of FAIL lines. Diagnostics: $WORK/blockers3.log (no key, token or secret value).
#
#   scripts/live/blockers3.sh            start four machines and a client container, `nca init` on m1, then the JOINS
#                                        step enrols m2 (controller, --ingress), m3 (controller, through a non-leader)
#                                        and m4 (worker) and every other step runs
#   scripts/live/blockers3.sh --attach   run on the machines of an earlier LIVE_KEEP=1 run of this script (WORK must be
#                                        that run's work directory); the steps after JOINS need m1 init, m2 controller
#                                        with ingress, m3 controller, m4 worker
#   BLK3_ONLY="DNS60 EDGE302" scripts/live/blockers3.sh --attach
#   BLK3_ONLY=SEC202 scripts/live/blockers3.sh
#                                        start an isolated cluster of three controllers for SEC-202
#   BLK3_ONLY=COR317 scripts/live/blockers3.sh
#                                        start an isolated cluster of three controllers for COR-317
#
# Steps (the destructive ones last):
#   JOINS      COR-007 (status fields, machine active, the SDK from a client container over TLS, a one-pod app ready
#              within 60 s), COR-010 (join through any member with full machines and a pod that fits only the new one),
#              COR-011 (three voters, a deploy through each endpoint with a rising revision)
#   COR212X    COR-212 live parts (2), (3), (5), (6), (7): toggles, status codes 3 times each, a closed port, an app without health
#   COR212C    COR-212 (5), (7): status codes 3 times each, an app without health opening its port late, and 3 repetitions
#              each of a refused connection with health and a TCP connect to an open and to a closed port without health
#   COR212N    COR-212 (4): one of 3 pods behind a route answers ready 503 from its first probe; 0 of the requests (20 per
#              second for 75 s) reach it, its own request log shows only probes; switched to 200 it then gets requests
#   COR215     COR-215 (6): a secret rotation rolls api and db only, never more than 4 and 2 pods, v1 to v2, a cron run prints v2
#   FT201      FT-201 live: five kills of the leader's daemon with a client on a follower writing 10 per second, and the
#              negative control (a client with only the killed endpoint)
#   FT202      FT-202 live: three failing updates for 12 minutes with the old pods serving (runs in the background
#              from its start to the SEC steps, its verdict lines are printed by FT202WAIT)
#   COR301     COR-301 live: a memory rule 1..4, up to 4 pods and back to 1 after the load stops
#   COR317     COR-317 live: 20 volume.create, 20 volume.attach and 20 capacity.needed; one run per event id of the
#              right handler (the exact type before the pattern, a second app's pattern), a machine.joined (m3 leaves
#              and joins again) that starts nothing, NCA_EVENT = webhook body = cluster.watch() event, runs on
#              controllers only, a handler with port and health that gets no probe and no DNS name, delivered after
#              exit 0, and a Python handler using the SDK's environment helpers
#   SEC202     SEC-202 live: a read key and a join token against the CLI and the admin routes
#   SEC204     SEC-204 live: canary values through 60 or more calls, a scan of every output for four encodings
#   FT304      FT-304 live: a local volume on m4 while its machine container is stopped for 3 real minutes, and run 2
#              with a forced removal
#
#   DNS60      an app of 60 pods resolves completely from inside a pod: `getent`, a UDP query without EDNS (the
#              truncation bit is set), the TCP retry (all 60 and exactly the ready pods' addresses), a UDP query
#              with a 1232-byte EDNS buffer
#   COR125     COR-125 four times: pod_count equals the listed pods, also after a cron is removed (decision 54)
#   DNSREADY   COR-209 (4): a pod that reads `ready: false` is out of `<app>.internal` within 5 s of that reading
#              (decision 66); the per-pod names do not resolve
#   PROXYDOWN  decision 50 / 71: with a machine's daemon stopped its proxy keeps serving every route through its
#              resolver container, and takes a change (a new route, a new pod) within seconds of the daemon's return
#   LEADERDEP  decision 56: a deploy made within a second of killing the leader's daemon is ready within seconds and has
#              no pod on the dead machine (1.1.0 before the fix: 66.7 s)
#   EDGE302    a leave and a drain refused for a local volume name the app and the volume, on a worker; nothing moves
#   LEAVEWRITE COR-018: writes sent to the leader while it leaves are answered within a second or refused at once
#
# Environment: NCA_BIN (default daemon/target/release/nca), LIVE_KEEP=1, LIVE_PREFIX (nca-blk3), LIVE_SUBNET_PREFIX
# (172.31.247), LIVE_CPUS (2), LIVE_MEMORY (2g), WORK.
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
LIVE_PREFIX=${LIVE_PREFIX:-nca-blk3}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247}
LIVE_MEMORY=${LIVE_MEMORY:-2g}
WORK=${WORK:-$ROOT/target/live/blockers3}
LOG=$WORK/blockers3.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
mkdir -p "$WORK"
if [ "$MODE" != --attach ]; then : >"$LOG"; fi
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
MACHINES=(m1 m2 m3 m4)
LIVE_IMAGES+=(alpine:3.20 "$CLIENT_IMAGE")
CONTROLLERS="m1 m2 m3"
MIB=1048576
KEY_FILE=$WORK/api_key
CTX_HOME=$WORK/home

BLK_FAIL=0
BLK_SEEN=0
declare -A BLK_OK=()

cleanup() {
	jobs -p | xargs -r kill 2>/dev/null
	stream_stop s3 2>/dev/null
	if [ "$MODE" = --attach ] || [ "${LIVE_KEEP:-0}" = 1 ]; then log "machines left running"; else teardown; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

pass() { printf 'PASS %s %s\n' "$1" "$2"; log "PASS $1 $2"; BLK_SEEN=$((BLK_SEEN + 1)); }
fail() { printf 'FAIL %s %s\n' "$1" "$2"; log "FAIL $1 $2"; BLK_SEEN=$((BLK_SEEN + 1)); BLK_FAIL=$((BLK_FAIL + 1)); }
note() { printf 'NOTE %s %s\n' "$1" "$2"; log "NOTE $1 $2"; }
verdict() { if [ "$2" = 1 ]; then pass "$1" "$3"; else fail "$1" "$3"; fi; }

blk() {
	local id=$1 fn=$2 before
	if [ -n "${BLK3_ONLY:-}" ]; then case " $BLK3_ONLY " in *" $id "*) ;; *) return ;; esac; fi
	log "--- step $id"
	printf 'STEP %s\n' "$id"
	before=$BLK_SEEN
	"$fn" || true
	if [ "$BLK_SEEN" = "$before" ]; then fail "$id" "the step printed no verdict"; fi
}

# ── helpers ─────────────────────────────────────────────────────────────────────────────────

on_m() { local m=$1 f=$2; mx "$m" sh -c "cat > /tmp/$f"; }
on_m1() { on_m m1 "$1"; }
nca_q() {
	local m
	for m in $CONTROLLERS; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1 </dev/null; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
# nca_via M ARGS...: the CLI on that controller only.
nca_via() { local m=$1; shift; nca_on "$m" "$@"; }
app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
machines_up() { nca_q machines | python3 "$HERE/lj.py" machines-up "$1"; }
machine_id_of() { nca_q machines | python3 "$HERE/lj.py" machine-id "$(ip_of "$1"):7400"; }
machine_of_id() { local m; for m in "${MACHINES[@]}"; do [ "$(machine_id_of "$m")" = "$1" ] && { echo "$m"; return 0; }; done; return 1; }
leader_machine() {
	local id
	id=$(nca_q cluster status | python3 "$HERE/lj.py" get leader_id) || return 1
	machine_of_id "$id"
}
mono_ms() { awk '{ printf "%d", $1 * 1000 }' /proc/uptime; }
deploy_file() {
	if [ -n "${2:-}" ]; then MX_TIMEOUT=$(($2 + 60)) nca_on m1 app deploy -f "/tmp/$1" --wait "${2}s"; else nca_on m1 app deploy -f "/tmp/$1"; fi
}
mkdeploy() {
	local id=$1 wait=$2
	shift 2
	python3 "$HERE/mkapp.py" "$id" "$@" | on_m1 "b3-$id.json" && deploy_file "b3-$id.json" "$wait" >>"$LOG" 2>&1
}
app_json() { # ID SCALE CMD [extra mkapp flags...]
	local id=$1 scale=$2 cmd=$3
	shift 3
	mkdeploy "$id" 150 --image busybox:stable --scale "$scale" --cpu 0.05 --mem 48 --health / --cmd "$cmd" "$@"
}
hnca() { HOME=$CTX_HOME timeout 120 "$NCA_BIN" --context b3 --json "$@" 2>>"$LOG"; }
ctns_on() {
	mx "$1" docker ps --filter label=nca.op=instance --format '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.allocated_at"}} {{.Label "nca.generation"}} {{.Names}}' </dev/null 2>/dev/null
}
ctn_ids() { local m; for m in "${MACHINES[@]}"; do machine_running "$m" || continue; ctns_on "$m" | awk -v m="$m" -v a="$1/" 'index($2, a) == 1 { print m, $1 }'; done; }
# pod_addrs APP: the addresses of the app's pods, sorted, one per line.
pod_addrs() { nca_q app pods "$1" | python3 -c 'import json,sys; print("\n".join(sorted(a for p in json.load(sys.stdin)["items"] if p.get("ready") for a in p.get("addresses", []))))'; }
web_cmd() { # ID: a pod that answers "ID-<hostname>" on 8080
	printf 'mkdir -p /www; echo %s-$(hostname) > /www/index.html; exec httpd -f -p 8080 -h /www' "$1"
}

stream_start() { # NAME HOSTS IPS(comma)
	rm -f "$WORK/$1.flow" "$WORK/$1.flow.stop"
	FLOW_BODY=1 FLOW_PERIOD=${STREAM_PERIOD:-0.1} python3 "$HERE/request_stream.py" "$WORK/$1.flow" "$3" "$2" 3 >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/$1.pid"
	disown $!
}
stream_stop() {
	touch "$WORK/$1.flow.stop"
	if [ -f "$WORK/$1.pid" ]; then for _ in $(seq 1 100); do kill -0 "$(cat "$WORK/$1.pid")" 2>/dev/null || break; sleep 0.2; done; fi
	rm -f "$WORK/$1.flow.stop" "$WORK/$1.pid"
}

# ── setup ───────────────────────────────────────────────────────────────────────────────────

join_blk() { # M ROLE [FLAGS]: invite and join through $JOIN_PEER (m1)
	local m=$1 role=$2 out join peer=${JOIN_PEER:-m1}
	shift 2
	out=$(nca_on "$peer" machine invite --role "$role") || return 1
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of "$peer"):7400" --token-stdin --advertise "$(ip_of "$m"):7400" "$@" >>"$LOG"
}

setup_machines() {
	local m
	[ -x "$NCA_BIN" ] || { log "NCA_BIN=$NCA_BIN is not an executable"; return 1; }
	teardown
	build_machine_image || return 1
	pull_and_save_images || return 1
	start_machines || return 1
	prepare_machines || return 1
	rm -f "$WORK/images.tar"
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || return 1
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	(umask 077 && MX_TIMEOUT=180 nca_on m1 init --name prod --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE") || return 1
	CONTROLLERS="m1"
	start_client || return 1
}
setup_context() {
	mkdir -p "$CTX_HOME"
	HOME=$CTX_HOME "$NCA_BIN" context add b3 --endpoint "$(ip_of m1):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1 || return 1
	(umask 077 && printf 'Authorization: Bearer %s\n' "$(cat "$KEY_FILE")" >"$WORK/auth.hdr")
	hnca machines >/dev/null
}
three_controller_voters() {
	nca_on m1 cluster status | python3 -c 'import json,sys
s = json.load(sys.stdin)
sys.exit(not (s["machine_count"] == 3 and len(s["voter_ids"]) == 3 and s["leader_id"] in s["voter_ids"]))'
}
setup_three_controller_machines() {
	MACHINES=(m1 m2 m3)
	setup_machines || return 1
	join_blk m2 controller || return 1
	join_blk m3 controller || return 1
	CONTROLLERS="m1 m2 m3"
	wait_until 60 "three active machines" machines_up 3 || return 1
	wait_until 60 "three voters" three_controller_voters || return 1
	pass "$1" "live topology has three active machines, all three voters, with an elected leader"
}
# sdk_py CODE [MACHINE]: Python 3.11 and the SDK source in the client container, the endpoint of that machine (m1)
# and the init key in the environment; stdout returned.
sdk_py() {
	printf '%s\n' "$1" | docker exec -i -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of "${2:-m1}"):7400" \
		-e "NCA_API_KEY=$(cat "$KEY_FILE")" "$(ctr client)" timeout 300 python3 - 2>>"$LOG"
}
# api M PATH [curl args]: the admin key against that machine's endpoint, the body on stdout.
api() {
	local m=$1 p=$2
	shift 2
	curl -ks -m 20 -H @"$WORK/auth.hdr" "$@" "https://$(ip_of "$m"):7400$p"
}
pods_machines() { nca_q app pods "$1" | python3 -c 'import json,sys; print(" ".join(sorted(p["machine_id"] for p in json.load(sys.stdin)["items"])))'; }
app_field() { nca_q app status "$1" | python3 "$HERE/lj.py" get "$2"; }
n_pods() { nca_q app pods "$1" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["items"]))'; }

# ── JOINS: COR-007, COR-010, COR-011 ────────────────────────────────────────────────────────

hctx() { local c=$1; shift; HOME=$CTX_HOME timeout 120 "$NCA_BIN" --context "$c" --json "$@" 2>>"$LOG"; }
# machine_json M: the item of `nca machines` for that machine, as JSON ("{}" when it is not listed).
machine_json() { nca_q machines | python3 -c 'import json,sys; a=sys.argv[1]; print(json.dumps(next((m for m in json.load(sys.stdin)["items"] if m["address"] == a), {})))' "$(ip_of "$1"):7400"; }
# jf JSON KEY: one top-level field of a JSON object; a string without quotes, anything else as JSON.
jf() { python3 -c 'import json,sys; v=json.loads(sys.argv[1]).get(sys.argv[2]); print(v if isinstance(v, str) else json.dumps(v))' "$1" "$2"; }
# all_full N: exactly N machines are active and each has less than 0.5 CPU available (a test pod of 0.5 fits on none).
all_full() {
	nca_q machines | python3 -c '
import json,sys
ms = [m for m in json.load(sys.stdin)["items"] if m["status"] == "active"]
print(" ".join("%s=%.2f" % (m["address"].split(":")[0].split(".")[-1], m["resources"]["available"]["cpu"]) for m in ms))
sys.exit(0 if len(ms) == int(sys.argv[1]) and all(m["resources"]["available"]["cpu"] < 0.5 for m in ms) else 1)' "$1"
}
min_avail_cpu() { nca_q machines | python3 -c 'import json,sys; print(min(m["resources"]["available"]["cpu"] for m in json.load(sys.stdin)["items"] if m["status"] == "active"))'; }

FILL_CPU=1
NENR=1
# fill_to N: the filler app `fill` has one pod of FILL_CPU on each of the N enrolled machines, so each is full.
fill_to() {
	app_json fill "$1" "$(web_cmd fill)" --cpu "$FILL_CPU" --mem 32 || return 1
	wait_until 120 "all $1 machines full" all_full "$1"
}

# join_check M ROLE PEER INGRESS(true|false) [join flags]: COR-010 for one machine.
join_check() {
	local m=$1 role=$2 peer=$3 want_ing=$4 ok t0 t1 ms rc ip mj id arch have_arch have_ver want_ver ips tp tms pm
	shift 4
	ip=$(ip_of "$m")
	nca_q machines | python3 "$HERE/lj.py" machine-id "$ip:7400" >/dev/null && ok=0 || ok=1
	verdict COR-010 "$ok" "precondition: $m is absent from nca machines before its join"
	local full
	full=$(all_full "$NENR") && ok=1 || ok=0
	verdict COR-010 "$ok" "precondition: before the join of $m every enrolled machine is full (CPU available by machine, .11 is m1: $full; the test pod asks 0.5)"
	t0=$(mono_ms)
	JOIN_PEER=$peer join_blk "$m" "$role" "$@"
	rc=$?
	t1=$(mono_ms)
	ms=$((t1 - t0))
	NENR=$((NENR + 1))
	[ "$rc" = 0 ] && [ "$ms" -le 30000 ] && ok=1 || ok=0
	verdict COR-010 "$ok" "nca join of $m ($role, flags: ${*:-none}) through $peer exits $rc after $ms ms (want 0 within 30000 ms)"
	# a pod with scale=1 that fits only the new machine
	tp=tp-$m
	app_json "$tp" 1 "$(web_cmd "$tp")" --cpu 0.5 --mem 32
	tms=$(($(mono_ms) - t1))
	id=$(machine_id_of "$m")
	pm=$(pods_machines "$tp")
	[ -n "$id" ] && [ "$pm" = "$id" ] && [ "$tms" -le 60000 ] && [ "$(app_field "$tp" ready_pods)" = 1 ] && ok=1 || ok=0
	verdict COR-010 "$ok" "app $tp (scale=1, 0.5 CPU, fits only $m) has its pod ready on $m ($id) $tms ms after the join returned (want within 60000 ms); pod machine(s): ${pm:-none}"
	mj=$(machine_json "$m")
	[ "$(jf "$mj" status)" = active ] && ok=1 || ok=0
	verdict COR-010 "$ok" "$m is listed with status $(jf "$mj" status), role $(jf "$mj" role), last_seen age $(( $(date +%s%3N) - $(jf "$mj" last_seen) )) ms"
	arch=$(mx "$m" uname -m </dev/null)
	case $arch in x86_64) have_arch=amd64 ;; aarch64) have_arch=arm64 ;; *) have_arch=$arch ;; esac
	ips=$(mx "$m" ip -4 -o addr </dev/null | tr '\n' ' ')
	have_ver=$(mx "$m" nca version </dev/null | grep -o '[0-9][0-9.]*[0-9]' | head -n 1)
	want_ver=$(jf "$mj" daemon_version)
	case $ips in *" $ip/"* | *"inet $ip/"*) ok=1 ;; *) ok=0 ;; esac
	[ "$(jf "$mj" address)" = "$ip:7400" ] || ok=0
	[ "$(jf "$mj" architecture)" = "$have_arch" ] || ok=0
	[ -n "$have_ver" ] && [ "$want_ver" = "$have_ver" ] || ok=0
	verdict COR-010 "$ok" "the listing of $m equals what the machine reports: address $(jf "$mj" address) (ip addr has $ip), architecture $(jf "$mj" architecture) (uname -m $arch), daemon_version $want_ver (nca version $have_ver)"
	[ "$(jf "$mj" ingress)" = "$want_ing" ] && ok=1 || ok=0
	verdict COR-010 "$ok" "ingress of $m is $(jf "$mj" ingress) (want $want_ing)"
	nca_q app remove "$tp" >>"$LOG" 2>&1
}

step_joins() {
	local ok st id f t0 ms out sdk fcpu peer lead k rev0 prev rev ids want n3
	# ── COR-007 on the init machine
	st=$(nca_on m1 cluster status)
	f() { printf '%s' "$st" | python3 "$HERE/lj.py" "$@"; }
	[ "$(f get name)" = prod ] && [ "$(f len voter_ids)" = 1 ] && [ "$(f path voter_ids.0)" = "$(f get leader_id)" ] && [ "$(f get machine_count)" = 1 ] && [ "$(f get app_count)" = 0 ] && [ "$(f get pod_count)" = 0 ] && ok=1 || ok=0
	verdict COR-007 "$ok" "nca cluster status right after init: name $(f get name), $(f len voter_ids) voter ($(f path voter_ids.0)) equal to the leader ($(f get leader_id)), $(f get machine_count) machine, $(f get app_count) apps, $(f get pod_count) pods (the 30 s timing is measured in blockers2.sh INIT)"
	id=$(machine_id_of m1)
	[ "$(nca_on m1 machine get "$id" | python3 "$HERE/lj.py" get status)" = active ] && ok=1 || ok=0
	verdict COR-007 "$ok" "nca machine get $id: status $(nca_on m1 machine get "$id" | python3 "$HERE/lj.py" get status) (want active)"
	sdk=$(sdk_py 'import os
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    s = c.status()
    print("ok", s.name, len(s.voter_ids), s.machine_count, c.endpoint)')
	[ "$sdk" = "ok prod 1 1 https://$(ip_of m1):7400" ] && ok=1 || ok=0
	verdict COR-007 "$ok" "Cluster(url, api_key=<the printed key>).status() from the client container ($CLIENT_IP, python 3.11, TLS) answers: \"$sdk\""
	t0=$(mono_ms)
	app_json one 1 "$(web_cmd one)"
	ms=$(($(mono_ms) - t0))
	[ "$(pods_machines one)" = "$id" ] && [ "$(app_field one ready_pods)" = 1 ] && [ "$ms" -le 60000 ] && ok=1 || ok=0
	verdict COR-007 "$ok" "a one-pod app is deployed and its pod is ready on the init machine $ms ms after the deploy started (want within 60000 ms); revision $(app_field one revision)"
	nca_q app remove one >>"$LOG" 2>&1
	# ── fill every enrolled machine, then the joins
	fcpu=$(python3 -c 'import math,sys; print(math.floor((float(sys.argv[1]) - 0.25) * 100) / 100)' "$(min_avail_cpu)")
	FILL_CPU=$fcpu
	fill_to 1 || { fail COR-010 "the filler app did not fill m1 (FILL_CPU $FILL_CPU)"; return 1; }
	join_check m2 controller m1 true --ingress
	CONTROLLERS="m1 m2"
	app_remove_wait() { nca_q app remove "$1" >>"$LOG" 2>&1; }
	app_remove_wait tp-m2
	fill_to 2 || { fail COR-010 "the filler app did not fill m1 and m2"; return 1; }
	lead=$(leader_machine) || lead=m1
	if [ "$lead" = m1 ]; then peer=m2; else peer=m1; fi
	log "COR-010: the leader is $lead; m3 joins through $peer"
	t0=$(mono_ms)
	join_check m3 controller "$peer" false
	CONTROLLERS="m1 m2 m3"
	# ── COR-011: three voters within 30 s of the second join returning, and a deploy through every endpoint
	ids=$(for k in m1 m2 m3; do machine_id_of $k; done | sort | paste -sd,)
	voters3() { [ "$(nca_q cluster status | python3 -c 'import json,sys; print(",".join(sorted(json.load(sys.stdin)["voter_ids"])))')" = "$ids" ]; }
	wait_until 30 "voter list equals the three ids" voters3 && ok=1 || ok=0
	st=$(nca_q cluster status)
	verdict COR-011 "$ok" "nca cluster status after the second join: voter_ids $(printf '%s' "$st" | python3 -c 'import json,sys; print(",".join(sorted(json.load(sys.stdin)["voter_ids"])))') (want the three machine ids $ids), leader $(printf '%s' "$st" | python3 "$HERE/lj.py" get leader_id); the wait started when the m3 join returned"
	[ -n "$(printf '%s' "$st" | python3 "$HERE/lj.py" get leader_id)" ] && ok=1 || ok=0
	verdict COR-011 "$ok" "a leader is named: $(printf '%s' "$st" | python3 "$HERE/lj.py" get leader_id)"
	for k in 1 2 3; do HOME=$CTX_HOME "$NCA_BIN" context add "c$k" --endpoint "$(ip_of "m$k"):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1; done
	prev=$(printf '%s' "$st" | python3 "$HERE/lj.py" get revision)
	ok=1
	local seq=""
	for k in 1 2 3; do
		python3 "$HERE/mkapp.py" "rv$k" --scale 0 --cmd 'sleep 1' >"$WORK/rv$k.json"
		rev=$(hctx "c$k" app deploy -f "$WORK/rv$k.json" | python3 "$HERE/lj.py" get revision)
		seq="$seq m$k:$prev->${rev:-none}"
		[ -n "$rev" ] && [ "$rev" -gt "$prev" ] || ok=0
		prev=${rev:-$prev}
	done
	verdict COR-011 "$ok" "one deploy through each machine's endpoint (the host's context for m1, m2 and m3) returns a revision above the previous one:$seq"
	for k in 1 2 3; do nca_q app remove "rv$k" >>"$LOG" 2>&1; done
	# ── m4: a worker; the stateful pod of FT304 fits only it
	fill_to 3 || { fail COR-010 "the filler app did not fill m1, m2 and m3"; return 1; }
	local t4 id4 pm4
	t0=$(mono_ms)
	JOIN_PEER=m1 join_blk m4 worker
	rc=$?
	t4=$(mono_ms)
	NENR=4
	python3 "$HERE/mkapp.py" st --scale 1 --cpu 0.5 --mem 32 --health / --cmd "$ST_CMD" --volume /data:stv:persistent:64 | on_m1 b3-st.json
	deploy_file b3-st.json 60 >>"$LOG" 2>&1
	id4=$(machine_id_of m4)
	pm4=$(pods_machines st)
	[ "$rc" = 0 ] && [ $((t4 - t0)) -le 30000 ] && [ "$pm4" = "$id4" ] && [ "$(app_field st ready_pods)" = 1 ] && [ $(($(mono_ms) - t4)) -le 60000 ] && ok=1 || ok=0
	verdict COR-010 "$ok" "m4 joined as a worker through m1: exit $rc after $((t4 - t0)) ms; the pod of st (0.5 CPU, a local volume; kept for FT304) is ready on it $(($(mono_ms) - t4)) ms after the join returned (pod machine ${pm4:-none}, m4 is $id4)"
	wait_until 120 "4 machines up" machines_up 4
	nca_q app remove fill >>"$LOG" 2>&1
	return 0
}

# ensure_dq: the query pod `dq` (alpine: it has getent and a netcat; busybox:stable has neither getent nor a DNS client that
# retries over TCP). DQM and DQC: its machine and container id.
ensure_dq() {
	if [ -z "${DQC:-}" ] || [ "$(mx "${DQM:-m1}" docker ps -q --filter "id=${DQC:-none}" </dev/null | grep -c .)" != 1 ]; then
		mkdeploy dq 150 --image alpine:3.20 --scale 1 --cpu 0.02 --mem 16 --health none --cmd 'nc -lk -p 8080 -e /bin/cat' || return 1
		wait_until 60 "dq ready" app_ready dq 1 || return 1
		read -r DQM DQC < <(ctn_ids dq | head -n 1)
	fi
	[ -n "${DQC:-}" ]
}

# ensure_dqg: a glibc pod (python 3.11 slim, Debian) for getent: the musl resolver of alpine returns at most 48 addresses.
ensure_dqg() {
	if [ -z "${DQGC:-}" ] || [ "$(mx "${DQGM:-m1}" docker ps -q --filter "id=${DQGC:-none}" </dev/null | grep -c .)" != 1 ]; then
		mkdeploy dqg 200 --image "$CLIENT_IMAGE" --scale 1 --cpu 0.02 --mem 64 --health none --cmd 'python3 -m http.server 8080' || return 1
		wait_until 90 "dqg ready" app_ready dqg 1 || return 1
		read -r DQGM DQGC < <(ctn_ids dqg | head -n 1)
	fi
	[ -n "${DQGC:-}" ]
}

# ── DNS60 ───────────────────────────────────────────────────────────────────────────────────

# dns_py ACTION ...: builds a query and parses an answer (python on the host; the pod only has busybox tools).
dns_py() {
	python3 -c "$DNS_PY_SRC" "$@"
}
DNS_PY_SRC=$(
	cat <<'PY'
import base64, struct, sys

def build(name, edns):
    hdr = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 1 if edns else 0)
    qn = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    opt = b"\0" + struct.pack(">HHIH", 41, 1232, 0, 0) if edns else b""
    return hdr + qn + opt

def skip_name(b, i):
    while True:
        n = b[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n

def parse(b):
    flags, qd, an = struct.unpack(">HHH", b[2:8])
    i = 12
    for _ in range(qd):
        i = skip_name(b, i) + 4
    ips, opt = [], False
    for _ in range(an):
        i = skip_name(b, i)
        t, c, ttl, rl = struct.unpack(">HHIH", b[i:i + 10])
        i += 10
        if t == 1 and rl == 4:
            ips.append(".".join(str(x) for x in b[i:i + 4]))
        i += rl
    ar = struct.unpack(">H", b[10:12])[0]
    for _ in range(ar):
        if i >= len(b):
            break
        i = skip_name(b, i)
        t = struct.unpack(">H", b[i:i + 2])[0]
        opt = opt or t == 41
        rl = struct.unpack(">H", b[i + 8:i + 10])[0]
        i += 10 + rl
    return {"tc": bool(flags & 0x0200), "rcode": flags & 0xF, "answers": an, "ips": ips, "opt": opt, "bytes": len(b)}

act = sys.argv[1]
if act == "query":  # query NAME udp|tcp edns|plain -> base64 of the packet on stdout
    q = build(sys.argv[2], sys.argv[4] == "edns")
    if sys.argv[3] == "tcp":
        q = struct.pack(">H", len(q)) + q
    print(base64.b64encode(q).decode())
elif act == "parse":  # parse udp|tcp < od output (hex bytes)
    raw = bytes(int(x, 16) for x in sys.stdin.read().split())
    if sys.argv[2] == "tcp":
        if len(raw) < 2:
            print("EMPTY"); sys.exit(0)
        ln = struct.unpack(">H", raw[:2])[0]
        raw = raw[2:2 + ln]
    if len(raw) < 12:
        print("EMPTY"); sys.exit(0)
    r = parse(raw)
    print("tc=%d rcode=%d answers=%d opt=%d bytes=%d ips=%s" % (r["tc"], r["rcode"], r["answers"], r["opt"], r["bytes"], ",".join(sorted(r["ips"]))))
PY
)

# pod_query CID MACHINE NAME udp|tcp edns|plain: the answer summary read from inside the pod by raw UDP or TCP.
pod_query() {
	local cid=$1 m=$2 name=$3 proto=$4 edns=$5 hex
	hex=$(dns_py query "$name" "$proto" "$edns" | mx "$m" docker exec -i "$cid" sh -c '
		base64 -d > /tmp/q.bin
		ns=$(awk "/^nameserver/ {print \$2; exit}" /etc/resolv.conf)
		if [ "$1" = udp ]; then nc -u -w 2 "$ns" 53 < /tmp/q.bin; else nc -w 2 "$ns" 53 < /tmp/q.bin; fi | od -An -v -tx1' sh "$proto")
	printf '%s' "$hex" | dns_py parse "$proto"
}
pod_ns() { mx "$2" docker exec "$1" sh -c 'awk "/^nameserver/ {print \$2; exit}" /etc/resolv.conf' </dev/null; }

step_dns60() {
	local ok n t0 cid m want got udp tcp edns a60 c a
	a60=$(printf 'mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www')
	t0=$(now_ms)
	mkdeploy d60 420 --image busybox:stable --scale 60 --cpu 0.01 --mem 16 --health / --cmd "$a60" || { fail DNS60 "deploy of d60 (60 pods) failed or did not become ready in 420 s"; return 1; }
	wait_until 180 "d60 has 60 ready pods" app_ready d60 60
	n=$(($(now_ms) - t0))
	[ "$(nca_q app status d60 | python3 "$HERE/lj.py" get ready_pods)" = 60 ] && ok=1 || ok=0
	verdict DNS60 "$ok" "d60 has 60 ready pods $n ms after the deploy started (spread: $(nca_q app pods d60 | python3 -c 'import json,sys,collections; c=collections.Counter(p["machine_id"][-2:] for p in json.load(sys.stdin)["items"]); print(dict(c))'))"
	[ "$ok" = 1 ] || return 1
	want=$(pod_addrs d60)
	[ "$(printf '%s\n' "$want" | grep -c .)" = 60 ] && ok=1 || ok=0
	verdict DNS60 "$ok" "apps.pods lists 60 distinct ready addresses"
	ensure_dq || { fail DNS60 "the query pod dq did not start"; return 1; }
	m=$DQM
	cid=$DQC
	[ -n "${cid:-}" ] || { fail DNS60 "no container of d60 found"; return 1; }
	# getent from inside a pod (musl's resolver retries over TCP on truncation)
	ensure_dqg || { fail DNS60 "the glibc query pod dqg did not start"; return 1; }
	got=$(mx "$DQGM" docker exec "$DQGC" sh -c 'getent ahostsv4 d60.internal | awk "{print \$1}" | sort -u' </dev/null)
	c=$(printf '%s\n' "$got" | grep -c .)
	[ "$c" = 60 ] && [ "$(printf '%s\n' "$got" | sort)" = "$(printf '%s\n' "$want" | sort)" ] && ok=1 || ok=0
	verdict DNS60 "$ok" "getent ahostsv4 d60.internal inside a pod (nameserver $(pod_ns "$cid" "$m")) returns $c distinct addresses (want 60), equal to the ready pods' addresses: $([ "$ok" = 1 ] && echo yes || echo no)"
	udp=$(pod_query "$cid" "$m" d60.internal udp plain)
	log "DNS60 udp plain: $udp"
	case $udp in *"tc=1 "*) ok=1 ;; *) ok=0 ;; esac
	a=$(printf '%s' "$udp" | sed -n 's/.*answers=\([0-9]*\) .*/\1/p')
	[ "$ok" = 1 ] && [ -n "$a" ] && [ "$a" -lt 60 ] && [ "$(printf '%s' "$udp" | sed -n 's/.*bytes=\([0-9]*\) .*/\1/p')" -le 512 ] || ok=0
	verdict DNS60 "$ok" "UDP query without EDNS from inside the pod: ${udp%% ips=*} (want tc=1, fewer than 60 answers, at most 512 bytes)"
	tcp=$(pod_query "$cid" "$m" d60.internal tcp plain)
	log "DNS60 tcp: $tcp"
	[ "${tcp##*ips=}" = "$(printf '%s\n' "$want" | paste -sd, | tr -d ' ')" ] && case $tcp in *"tc=0 "*"answers=60 "*) true ;; *) false ;; esac && ok=1 || ok=0
	verdict DNS60 "$ok" "the TCP retry from inside the pod: ${tcp%% ips=*}; the 60 addresses equal the ready pods' addresses: $([ "${tcp##*ips=}" = "$(printf '%s\n' "$want" | paste -sd, | tr -d ' ')" ] && echo yes || echo no)"
	edns=$(pod_query "$cid" "$m" d60.internal udp edns)
	log "DNS60 udp edns: $edns"
	case $edns in *"tc=0 "*"answers=60 "*"opt=1 "*) ok=1 ;; *) ok=0 ;; esac
	verdict DNS60 "$ok" "UDP query with a 1232-byte EDNS buffer: ${edns%% ips=*} (want tc=0, 60 answers, the OPT record echoed)"
	# the per-pod names stay unresolvable
	got=$(mx "$m" docker exec "$cid" sh -c 'getent hosts "$(hostname).d60.internal" || echo none' </dev/null)
	[ "$got" = none ] && ok=1 || ok=0
	verdict DNS60 "$ok" "<pod>.d60.internal does not resolve: ${got:-empty}"
	nca_q app remove d60 >>"$LOG" 2>&1
	d60_gone() { ! nca_q app get d60 >/dev/null 2>&1; }
	wait_until 120 "d60 gone" d60_gone
	return 0
}

# ── DNSREADY: COR-209 (4), decision 66 ──────────────────────────────────────────────────────

probe_cmd() { # a CGI /cgi-bin/h that answers per /tmp/ready and /tmp/live (as in blockers2.sh)
	local script b64
	script='#!/bin/sh
q="$QUERY_STRING"
case "$q" in *probe=live*) f=/tmp/live;; *) f=/tmp/ready;; esac
c=$(cat $f 2>/dev/null); [ -n "$c" ] || c=200
age=$(( $(date +%s) - $(cat /tmp/born) ))
case "$q" in *probe=ready*) if [ $age -lt 20 ]; then c=503; fi;; esac
echo "$(date +%s) $q $c" >> /tmp/probe.log
printf "Status: %s X\r\nContent-Type: text/plain\r\n\r\nok\r\n" "$c"'
	b64=$(printf '%s\n' "$script" | base64 -w0)
	printf 'date +%%s > /tmp/born; mkdir -p /www/cgi-bin; echo %s | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' "$b64"
}

step_dnsready() {
	local ok i m cid ma mb ca cb bad_pod bad_ip t_false t_gone el want got
	mkdeploy dr 200 --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health /cgi-bin/h --cmd "$(probe_cmd)" || { fail COR-209 "deploy of dr failed"; return 1; }
	wait_until 120 "dr ready x3" app_ready dr 3 || { fail COR-209 "dr has not 3 ready pods"; return 1; }
	sleep 3
	local lines
	lines=$(ctn_ids dr)
	ensure_dq || { fail COR-209 "the query pod dq did not start"; return 1; }
	ma=$DQM
	ca=$DQC
	read -r mb cb < <(printf '%s\n' "$lines" | sed -n 1p)
	want=$(pod_addrs dr)
	got=$(mx "$ma" docker exec "$ca" sh -c 'getent ahostsv4 dr.internal | awk "{print \$1}" | sort -u' </dev/null)
	[ "$(printf '%s\n' "$got" | grep -c .)" = 3 ] && [ "$got" = "$want" ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) getent ahostsv4 dr.internal inside a dr pod returns exactly the 3 ready pod addresses: $(printf '%s' "$got" | tr '\n' ' ')"
	# the pod whose readiness is toggled: the one in container cb; its address and id
	bad_ip=$(mx "$mb" docker exec "$cb" sh -c 'hostname -i' </dev/null | awk '{print $1}')
	bad_pod=$(nca_q app pods dr | python3 -c 'import json,sys; print(next((p["id"] for p in json.load(sys.stdin)["items"] if sys.argv[1] in p.get("addresses", [])), ""))' "$bad_ip")
	log "COR-209: toggling $bad_pod ($bad_ip) on $mb"
	unready() { nca_q app pods dr | python3 -c 'import json,sys; sys.exit(0 if any(p["id"] == sys.argv[1] and not p["ready"] for p in json.load(sys.stdin)["items"]) else 1)' "$bad_pod"; }
	mx "$mb" docker exec "$cb" sh -c 'echo 503 > /tmp/ready' </dev/null
	local t_toggle
	t_toggle=$(mono_ms)
	t_false=""
	while [ $(($(mono_ms) - t_toggle)) -lt 60000 ]; do
		if unready; then t_false=$(mono_ms); break; fi
	done
	[ -n "$t_false" ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) the toggled pod reads ready: false ${t_false:+$((t_false - t_toggle)) ms after its readiness began to fail (3 failed ready probes at 5 s expected, limit 60000 ms)}"
	[ -n "$t_false" ] || { mx "$mb" docker exec "$cb" sh -c 'echo 200 > /tmp/ready' </dev/null; return 0; }
	t_gone=""
	local first_seen=""
	for i in $(seq 1 60); do
		got=$(mx "$ma" docker exec "$ca" sh -c 'getent ahostsv4 dr.internal | awk "{print \$1}" | sort -u' </dev/null)
		if ! printf '%s\n' "$got" | grep -qx "$bad_ip"; then t_gone=$(mono_ms); break; fi
		sleep 0.1
	done
	el=$((t_gone - t_false))
	[ -n "$t_gone" ] && [ "$el" -le 5000 ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) measured from the reading ready: false (decision 66), $bad_ip is out of dr.internal after ${el:-never} ms (limit 5000 ms; the reading and the lookup each cost about 0.3 s); answers now: $(printf '%s' "$got" | tr '\n' ' ')"
	got=$(mx "$ma" docker exec "$ca" sh -c 'getent ahostsv4 dr.internal | awk "{print \$1}" | sort -u | wc -l' </dev/null)
	[ "$got" = 2 ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) 2 addresses remain in dr.internal (got $got)"
	got=$(mx "$ma" docker exec "$ca" sh -c "getent hosts $bad_pod.dr.internal || getent hosts $bad_pod.internal || echo none" </dev/null)
	[ "$got" = none ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) <pod-id>.dr.internal and <pod-id>.internal give no answer: ${got:-empty}"
	# back to ready: the address returns
	mx "$mb" docker exec "$cb" sh -c 'echo 200 > /tmp/ready' </dev/null
	local t_back
	t_back=$(mono_ms)
	ok=0
	for i in $(seq 1 120); do
		got=$(mx "$ma" docker exec "$ca" sh -c 'getent ahostsv4 dr.internal | awk "{print \$1}" | sort -u' </dev/null)
		if printf '%s\n' "$got" | grep -qx "$bad_ip"; then ok=1; break; fi
		sleep 0.25
	done
	verdict COR-209 "$ok" "(4) after the answer is 200 again, $bad_ip is back in dr.internal after $(($(mono_ms) - t_back)) ms (limit 30000)"
	nca_q app remove dr >>"$LOG" 2>&1
	return 0
}

# ── COR125: pod_count equals the listed pods, also after a cron is removed (decision 54) ────

# counts_vs_lists: "OK apps A/A pods P/P machines M/M" or "DIFF ..." (cluster status against the full lists).
counts_vs_lists() {
	local st apps pods
	st=$(nca_q cluster status | tr -d '\n') || return 1
	apps=$(nca_q apps | tr -d '\n') || return 1
	pods=$(for a in $(printf '%s' "$apps" | python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))'); do nca_q app pods "$a" | tr -d '\n'; echo; done)
	python3 - "$st" "$apps" "$pods" "$(nca_q machines | tr -d '\n')" <<'PY'
import json, sys
st, apps, machines = json.loads(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[4])
n = sum(len(json.loads(l)["items"]) for l in sys.argv[3].splitlines() if l.strip())
ok = st.get("app_count") == len(apps["items"]) and st.get("pod_count") == n and st.get("machine_count") == len(machines["items"])
print(("OK" if ok else "DIFF") + " apps %s/%s pods %s/%s machines %s/%s" % (st.get("app_count"), len(apps["items"]), st.get("pod_count"), n, st.get("machine_count"), len(machines["items"])))
PY
}

step_cor125() {
	local ok round run i out bad t0 samples first
	app_json c125app 2 "$(web_cmd c125app)" || { fail COR-125 "deploy of c125app failed"; return 1; }
	wait_until 120 "c125app ready" app_ready c125app 2 || { fail COR-125 "c125app has not 2 ready pods"; return 1; }
	out=$(counts_vs_lists)
	[ "${out%% *}" = OK ] && ok=1 || ok=0
	verdict COR-125 "$ok" "before the cron rounds: $out"
	for round in 1 2 3 4; do
		python3 "$HERE/mkapp.py" cj --cron --cmd 'echo cj-ran; sleep 2' | on_m1 b3-cj.json
		nca_on m1 cron deploy -f /tmp/b3-cj.json >>"$LOG" 2>&1 || { fail COR-125 "round $round: cron deploy failed"; continue; }
		run=$(nca_on m1 cron trigger cj | python3 "$HERE/lj.py" get id)
		run_ok() { [ "$(nca_on m1 cron run get "$run" | python3 "$HERE/lj.py" get state)" = succeeded ]; }
		wait_until 120 "run $run succeeded" run_ok || { fail COR-125 "round $round: the run $run did not succeed in 120 s"; continue; }
		out=$(counts_vs_lists)
		[ "${out%% *}" = OK ] && ok=1 || ok=0
		verdict COR-125 "$ok" "round $round: with the cron's run finished (state succeeded), $out"
		nca_on m1 cron remove cj >>"$LOG" 2>&1 || { fail COR-125 "round $round: cron remove failed"; continue; }
		t0=$(mono_ms)
		bad=0
		samples=0
		first=""
		for i in $(seq 1 30); do
			out=$(counts_vs_lists)
			samples=$((samples + 1))
			[ "${out%% *}" = OK ] || { bad=$((bad + 1)); [ -n "$first" ] || first="$((($(mono_ms) - t0) / 1000)) s: $out"; }
			sleep 2
		done
		[ "$bad" = 0 ] && ok=1 || ok=0
		verdict COR-125 "$ok" "round $round: after the cron was removed, cluster status counts equal the lists in $((samples - bad)) of $samples samples over 60 s (the 1.1.0 build before the fix showed pod_count 1 with nothing listed for 45 s or more)${first:+; first difference $first}; last: $out"
	done
	nca_q app remove c125app >>"$LOG" 2>&1
	return 0
}

# ── PROXYDOWN ───────────────────────────────────────────────────────────────────────────────

# resolver_query M NAME: the answer of the machine's resolver container (host network, 127.0.0.1:2053) to an A query.
resolver_query() {
	dns_py query "$2" udp plain | mx "$1" docker run -i --rm --network host busybox:stable sh -c '
		base64 -d > /tmp/q.bin; nc -u -w 2 127.0.0.1 2053 < /tmp/q.bin | od -An -v -tx1' | dns_py parse udp
}

step_proxydown() {
	local ok m=m2 ip h lines name t0 t_up i failed total body seen up_ms code got a
	ip=$(ip_of $m)
	app_json px1 2 "$(web_cmd px1)" --route px1.b3.test || { fail DAEMON-DOWN "deploy of px1 failed"; return 1; }
	app_json px2 1 "$(web_cmd px2)" --route px2.b3.test || { fail DAEMON-DOWN "deploy of px2 failed"; return 1; }
	for h in px1 px2; do wait_until 60 "$h via $m" curl -fsS -m 3 -o /dev/null -H "Host: $h.b3.test" "http://$ip/" || { fail DAEMON-DOWN "$h.b3.test does not answer through $m"; return 1; }; done
	log "hosts file on $m: $(mx $m cat /var/lib/nca/caddy/upstreams/hosts </dev/null | tr '\n' ';')"
	stream_start px "px1.b3.test,px2.b3.test" "$ip"
	sleep 5
	mx $m nca stop >>"$LOG" 2>&1 </dev/null
	[ "$(mx $m systemctl is-active nca </dev/null)" = inactive ] && ok=1 || ok=0
	verdict DAEMON-DOWN "$ok" "the daemon on $m is stopped (systemctl is-active nca: $(mx $m systemctl is-active nca </dev/null))"
	[ "$(mx $m docker ps --format '{{.Names}}' </dev/null | grep -cx 'nca-caddy')" = 1 ] && [ "$(mx $m docker ps --format '{{.Names}}' </dev/null | grep -cx 'nca-caddy-dns')" = 1 ] && ok=1 || ok=0
	verdict DAEMON-DOWN "$ok" "with the daemon down the proxy container (nca-caddy) and the resolver container (nca-caddy-dns) of $m are running: $(mx $m docker ps --format '{{.Names}} {{.Status}}' </dev/null | grep caddy | tr '\n' ';')"
	# the resolver container answers for the routes' upstream names while the daemon is down
	lines=$(mx $m cat /var/lib/nca/caddy/upstreams/hosts </dev/null)
	ok=1
	local checked=""
	while read -r addr name; do
		[ -n "$name" ] || continue
		case $name in px*) ;; *) continue ;; esac
		got=$(resolver_query $m "$name")
		log "resolver $name -> $got"
		printf '%s' "$got" | grep -q "rcode=0 " && printf '%s' "$got" | grep -q "$addr" || ok=0
		checked="$checked $name"
	done <<<"$lines"
	[ -n "$checked" ] || ok=0
	verdict DAEMON-DOWN "$ok" "while the daemon is down the resolver container answers (127.0.0.1:2053, from a host-network client) every upstream name of the hosts file for px1 and px2 with the pod addresses of the file:$checked"
	# a change while it is down: a new app and a larger px1 through another controller
	app_json px3 1 "$(web_cmd px3)" --route px3.b3.test || log "deploy of px3 failed"
	app_json px1 3 "$(web_cmd px1)" --route px1.b3.test || log "deploy of px1 x3 failed"
	sleep 30
	stream_stop px
	failed=$(awk '$5 != 200 {f++} END {print f + 0}' "$WORK/px.flow")
	total=$(wc -l <"$WORK/px.flow")
	[ "$failed" = 0 ] && [ "$total" -ge 400 ] && ok=1 || ok=0
	verdict DAEMON-DOWN "$ok" "requests through $m's ingress for px1 and px2 during about 40 s with its daemon down (changes made on the others meanwhile): $total requests, $failed failed (first: $(awk '$5 != 200 {print $5, $7; exit}' "$WORK/px.flow"))"
	# the new route is not served yet (the daemon is the one that changes the proxy), and the pod set is the old one
	body=$(curl -s -m 3 -o /dev/null -w '%{http_code}' -H "Host: px3.b3.test" "http://$ip/")
	log "px3 through $m with its daemon down: $body"
	# the return
	t0=$(mono_ms)
	mx $m nca start >>"$LOG" 2>&1 </dev/null
	local t_started
	t_started=$(mono_ms)
	t_up=""
	for i in $(seq 1 400); do
		code=$(curl -s -m 2 -o /dev/null -w '%{http_code}' -H "Host: px3.b3.test" "http://$ip/")
		if [ "$code" = 200 ]; then t_up=$(mono_ms); break; fi
		sleep 0.1
	done
	[ -n "$t_up" ] && up_ms=$((t_up - t_started)) || up_ms=""
	[ -n "$up_ms" ] && [ "$up_ms" -le 15000 ] && ok=1 || ok=0
	verdict DAEMON-DOWN "$ok" "the route made while $m's daemon was down (px3, code before $body) answers 200 through $m ${up_ms:-never} ms after the start command returned (limit 15000 ms; the start command itself took $((t_started - t0)) ms)"
	seen=""
	local t_pods=""
	for i in $(seq 1 200); do
		seen=$(for k in $(seq 1 30); do curl -s -m 2 -H "Host: px1.b3.test" "http://$ip/"; done | sort -u | wc -l)
		[ "$seen" = 3 ] && { t_pods=$(mono_ms); break; }
		sleep 0.2
	done
	[ -n "$t_pods" ] && [ $((t_pods - t_started)) -le 40000 ] && ok=1 || ok=0
	verdict DAEMON-DOWN "$ok" "px1 was scaled from 2 to 3 while $m's daemon was down: all 3 pods answer through $m ${t_pods:+$((t_pods - t_started)) ms after the start command returned (limit 40000 ms)}; distinct answers in the last sample: $seen"
	app_json px1 2 "$(web_cmd px1)" --route px1.b3.test >/dev/null 2>&1
	for a in px1 px2 px3; do nca_q app remove "$a" >>"$LOG" 2>&1; done
	wait_until 120 "$m up" machines_up 4
	return 0
}

# ── LEADERDEP: decision 56 ──────────────────────────────────────────────────────────────────

step_leaderdep() {
	local ok l t_kill t_ready el other id bad pods via
	l=$(leader_machine) || { fail LEADER-DEPLOY "no leader found"; return 1; }
	id=$(machine_id_of "$l")
	for via in m1 m2 m3; do [ "$via" != "$l" ] && { other=$via; break; }; done
	log "LEADER-DEPLOY: leader $l ($id), deploy through $other"
	python3 "$HERE/mkapp.py" ld --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health / --cmd "$(web_cmd ld)" | on_m "$other" b3-ld.json
	t_kill=$(mono_ms)
	mx "$l" sh -c 'systemctl kill -s SIGKILL nca; systemctl stop nca' >>"$LOG" 2>&1 </dev/null
	local t_issued
	t_issued=$(mono_ms)
	MX_TIMEOUT=200 nca_on "$other" app deploy -f /tmp/b3-ld.json --wait 150s >>"$LOG" 2>&1
	local rc=$?
	t_ready=$(mono_ms)
	el=$((t_ready - t_kill))
	pods=$(nca_via "$other" app pods ld | python3 -c 'import json,sys; print(" ".join("%s:%s" % (p["machine_id"], p["status"]) for p in json.load(sys.stdin)["items"]))')
	bad=$(printf '%s\n' "$pods" | tr ' ' '\n' | grep -c "^$id:")
	log "LEADER-DEPLOY: rc=$rc ready after $el ms, pods: $pods"
	[ "$rc" = 0 ] && [ "$el" -le 20000 ] && ok=1 || ok=0
	verdict LEADER-DEPLOY "$ok" "a deploy issued $((t_issued - t_kill)) ms after the SIGKILL of the leader's daemon ($l, stopped for good so that systemd does not restart it) was ready (exit $rc) $el ms after the kill (limit 20000 ms; 1.1.0 before the fix 66.7 s)"
	[ "$bad" = 0 ] && [ "$(printf '%s\n' "$pods" | tr ' ' '\n' | grep -c ':ready$')" = 3 ] && ok=1 || ok=0
	verdict LEADER-DEPLOY "$ok" "no pod of ld is on the machine whose daemon was killed ($l): $bad there; pods: $(printf '%s' "$pods" | sed "s/$id/$l/g")"
	mx "$l" systemctl start nca >>"$LOG" 2>&1 </dev/null
	wait_until 180 "4 machines up" machines_up 4
	nca_q app remove ld >>"$LOG" 2>&1
	return 0
}

# ── EDGE302 ─────────────────────────────────────────────────────────────────────────────────

step_edge302() {
	local ok m=m4 id t0 ms out rc cid before after k pend
	id=$(machine_id_of $m)
	app_json ev 4 "cd /data; if [ ! -f data.sha ]; then head -c 4194304 /dev/urandom > data.bin; sync; sha256sum data.bin > data.sha; sync; fi; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www" --volume /data:vdata:persistent:64:noretain || { fail EDGE-302 "deploy of ev failed"; return 1; }
	wait_until 120 "ev ready x4" app_ready ev 4 || { fail EDGE-302 "ev has not 4 ready pods"; return 1; }
	read -r cid <<<"$(ctns_on $m | awk 'index($2, "ev/") == 1 {print $1; exit}')"
	[ -n "$cid" ] || { fail EDGE-302 "precondition: no pod of ev with its local volume on $m (the worker)"; return 1; }
	sleep 3
	snap() { { ctn_ids ev | sort; for mm in m1 m2 m3 m4; do ctns_on $mm | awk 'index($2, "ev/") == 1 {print $1}' | while read -r c; do echo "$mm $c $(mx $mm docker exec "$c" sh -c 'cd /data && sha256sum data.bin | cut -c1-16' </dev/null)"; done; done; } | sort; }
	before=$(snap)
	t0=$(mono_ms)
	out=$(mx $m nca machine leave 2>&1 </dev/null)
	rc=$?
	ms=$(($(mono_ms) - t0))
	log "EDGE-302 leave: rc=$rc ${ms}ms: $out"
	[ "$rc" != 0 ] && [ "$ms" -lt 5000 ] && printf '%s' "$out" | grep -q '\bev\b' && printf '%s' "$out" | grep -q 'vdata' && ok=1 || ok=0
	verdict EDGE-302 "$ok" "nca machine leave on the worker $m: exit $rc after $ms ms (want non-zero, under 5000 ms), the message names app 'ev' and volume 'vdata': \"$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-260)\""
	t0=$(mono_ms)
	out=$(mx m1 nca machine drain "$id" --timeout 2m 2>&1 </dev/null)
	rc=$?
	ms=$(($(mono_ms) - t0))
	log "EDGE-302 drain: rc=$rc ${ms}ms: $out"
	[ "$rc" != 0 ] && [ "$ms" -lt 5000 ] && printf '%s' "$out" | grep -q '\bev\b' && printf '%s' "$out" | grep -q 'vdata' && ok=1 || ok=0
	verdict EDGE-302 "$ok" "machines.drain of $m ($id): exit $rc after $ms ms (want non-zero, under 5000 ms), the message names app 'ev' and volume 'vdata': \"$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-260)\""
	[ "$(nca_q machine get "$id" | python3 "$HERE/lj.py" get status)" = active ] && nca_q machines | python3 "$HERE/lj.py" machine-id "$(ip_of $m):7400" >/dev/null && ok=1 || ok=0
	verdict EDGE-302 "$ok" "$m stays active and listed after both refusals (status $(nca_q machine get "$id" | python3 "$HERE/lj.py" get status))"
	# 120 s: container ids, file hashes, no pending pod
	ok=1
	for k in 1 2 3 4 5 6; do
		sleep 20
		after=$(snap)
		pend=$(nca_q app pods ev | python3 -c 'import json,sys; print(sum(1 for p in json.load(sys.stdin)["items"] if p["status"] == "pending"))')
		[ "$after" = "$before" ] && [ "$pend" = 0 ] || { ok=0; log "EDGE-302 changed at $((k * 20)) s: pending $pend; before: $before; after: $after"; break; }
	done
	verdict EDGE-302 "$ok" "for 120 s every pod of ev keeps its container id and the SHA-256 prefix of its 4 MiB file (4 pods, $(printf '%s\n' "$before" | awk 'NF == 3' | wc -l) checked), no pod of ev is pending"
	nca_q app remove ev >>"$LOG" 2>&1
	note EDGE-302 "not shown here: the in-process cases (c) to (f) (a pod that fits nowhere, a drain timeout, concurrent drains), the removal of the app with retain=true so only a retained volume stays (the retained case is the in-process test)"
	return 0
}

# ── LEAVEWRITE: COR-018 ─────────────────────────────────────────────────────────────────────

step_leavewrite() {
	local ok l lid lip t0 ms rc out n
	l=$(leader_machine) || { fail COR-018 "no leader found"; return 1; }
	lid=$(machine_id_of "$l")
	lip=$(ip_of "$l")
	(umask 077 && printf 'Authorization: Bearer %s\n' "$(cat "$KEY_FILE")" >"$WORK/auth.hdr")
	cat >"$WORK/leaver.sh" <<'SH'
#!/usr/bin/env bash
# leaver.sh IP OUT SECONDS HDR: PUT a changed secret value through the leader about 20 times a second; one line per call:
# start_ms duration_ms http_code curl_exit
ip=$1 out=$2 secs=$3 hdr=$4
end=$(( $(date +%s) + secs ))
: >"$out"
i=0
while [ "$(date +%s)" -lt "$end" ]; do
	i=$((i + 1))
	t0=$(date +%s%3N)
	code=$(curl -ks -m 10 -o /dev/null -w '%{http_code}' -X PUT -H @"$hdr" -H 'Content-Type: application/json' -H "Idempotency-Key: leave-$$-$i" \
		--data "{\"value\": \"v$i-$t0\"}" "https://$ip:7400/v2/secrets/leave-w")
	rc=$?
	t1=$(date +%s%3N)
	echo "$t0 $((t1 - t0)) $code $rc" >>"$out"
	sleep 0.05
done
SH
	bash "$WORK/leaver.sh" "$lip" "$WORK/leaver.out" 50 "$WORK/auth.hdr" &
	local wp=$!
	sleep 4
	log "COR-018: leader $l ($lid) leaves"
	t0=$(mono_ms)
	out=$(MX_TIMEOUT=240 mx "$l" nca machine leave 2>&1 </dev/null)
	rc=$?
	ms=$(($(mono_ms) - t0))
	log "COR-018 leave: rc=$rc ${ms}ms: $out"
	wait "$wp"
	n=$(wc -l <"$WORK/leaver.out")
	python3 - "$WORK/leaver.out" >"$WORK/leaver.sum" <<'PY' && ok=1 || ok=0
import sys, collections
rows = [l.split() for l in open(sys.argv[1]) if l.strip()]
slow = [r for r in rows if int(r[1]) >= 1000]
by = collections.Counter("%s/curl%s" % (r[2], r[3]) for r in rows)
worst = max((int(r[1]) for r in rows), default=0)
print("%d writes, answers by (http code / curl exit): %s, slowest %d ms, %d of 1000 ms or more" % (len(rows), dict(by), worst, len(slow)))
sys.exit(0 if rows and not slow and any(r[2] == "200" for r in rows) else 1)
PY
	verdict COR-018 "$ok" "writes (PUT /v2/secrets) sent to the leader $l's own endpoint about 20 times a second from 4 s before until after its leave (exit $rc after $ms ms): $(cat "$WORK/leaver.sum") (every write answered or refused within 1 s; at least one answered before the leave)"
	[ "$rc" = 0 ] && ok=1 || ok=0
	verdict COR-018 "$ok" "nca machine leave on the leader $l exited $rc after $ms ms: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-160)"
	# the leader is gone from the list on a remaining machine; put the cluster back (purge and join again)
	local other
	for other in m1 m2 m3; do [ "$other" != "$l" ] && break; done
	gone() { ! nca_via "$other" machines | python3 "$HERE/lj.py" machine-id "$lip:7400" >/dev/null; }
	wait_until 120 "$l gone from the list" gone && ok=1 || ok=0
	verdict COR-018 "$ok" "$l ($lid) is absent from the machine list on $other after its leave"
	mx "$l" journalctl -u nca --no-pager -o short-iso --since "-3min" </dev/null 2>&1 | grep -v -i 'token\|api_key\|secret' | tail -n 150 >"$WORK/leave-$l-journal.txt"
	MX_TIMEOUT=300 mx "$l" nca uninstall --purge >>"$LOG" 2>&1 </dev/null
	mx "$l" nca install >>"$LOG" 2>&1 </dev/null
	wait_until 60 "socket on $l" mx "$l" test -S /run/nca/nca.sock
	CONTROLLERS="$other"
	JOIN_PEER="$other" join_blk "$l" controller && wait_until 180 "4 machines up" machines_up 4
	CONTROLLERS="m1 m2 m3"
	nca_q secret remove leave-w >>"$LOG" 2>&1
	return 0
}

# ── COR212X: COR-212 live parts (decision 66; blockers2.sh PROBES has the code-level cases) ──

# ctl_cmd ID [FIRST_READY [HTTPD_FLAGS]]: a pod with /cgi-bin/h answering per /tmp/ready, /tmp/live and /tmp/delay, logging
# every probe on arrival. FIRST_READY is written to /tmp/ready before the server starts (so the very first probe gets it);
# HTTPD_FLAGS (e.g. -vv: busybox httpd logs the path of every request it serves to the container log) go to httpd.
ctl_cmd() {
	local script b64 first="" flags=""
	[ -n "${2:-}" ] && first="echo $2 > /tmp/ready; "
	[ -n "${3:-}" ] && flags="$3 "
	script='#!/bin/sh
q="$QUERY_STRING"
case "$q" in *probe=live*) f=/tmp/live;; *) f=/tmp/ready;; esac
c=$(cat $f 2>/dev/null); [ -n "$c" ] || c=200
echo "$(date +%s) $q $c" >> /tmp/probe.log
d=$(cat /tmp/delay 2>/dev/null); [ -n "$d" ] && sleep $d
printf "Status: %s X\r\n" "$c"
case "$c" in 3*) printf "Location: /\r\n";; esac
printf "Content-Type: text/plain\r\n\r\nok\r\n"'
	b64=$(printf '%s\n' "$script" | base64 -w0)
	printf '%smkdir -p /www/cgi-bin; echo %s | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; echo %s-$(hostname) > /www/index.html; exec httpd -f %s-p 8080 -h /www' "$first" "$b64" "$1" "$flags"
}
# app_nw ID SCALE CMD [flags]: deploy without waiting for ready
app_nw() { local id=$1 scale=$2 cmd=$3; shift 3; mkdeploy "$id" "" --image busybox:stable --scale "$scale" --cpu 0.05 --mem 48 --health / --cmd "$cmd" "$@"; }
# pod_id_by_ip APP IP
pod_id_by_ip() { nca_q app pods "$1" | python3 -c 'import json,sys; print(next((p["id"] for p in json.load(sys.stdin)["items"] if sys.argv[1] in p.get("addresses", [])), ""))' "$2"; }
# ctn_ip M CID
ctn_ip() { mx "$1" docker exec "$2" hostname -i </dev/null | awk '{print $1}'; }
# watch_start NAME APPS SECONDS PERIOD: podwatch in the background through m1, output $WORK/NAME.pw
watch_start() {
	rm -f "$WORK/$1.pw"
	python3 "$HERE/podwatch.py" "https://$(ip_of m1):7400" "$WORK/auth.hdr" "$2" "$3" "$4" "$WORK/$1.pw" >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/$1.pwpid"
	disown $!
}
watch_stop() { [ -f "$WORK/$1.pwpid" ] && kill "$(cat "$WORK/$1.pwpid")" 2>/dev/null; rm -f "$WORK/$1.pwpid"; }
# pwq NAME POD FROM TO
pwq() { python3 "$HERE/pwq.py" "$WORK/$1.pw" "$2" "$3" "$4"; }
kv() { printf '%s' "$1" | tr ' ' '\n' | sed -n "s/^$2=//p"; } # "k=v k=v" KEY

step_cor212x() {
	local ok m cid cid2 m2 host pip pod ip2 probelog rdy live cad started started2 ids_before ids_after t_a t_b t_c t_d q rows i s
	app_json ct 3 "$(ctl_cmd ct)" --route ct.b3.test --health /cgi-bin/h >/dev/null 2>&1
	nca_q app status ct >/dev/null || { fail COR-212 "deploy of ct failed"; return 1; }
	# app_json has no --health override of its own: it passes --health / first, ours comes last and wins
	wait_until 120 "ct ready x3" app_ready ct 3 || { fail COR-212 "ct has not 3 ready pods"; return 1; }
	ip2=$(ip_of m2)
	wait_until 60 "ct via m2" curl -fsS -m 3 -o /dev/null -H "Host: ct.b3.test" "http://$ip2/" || { fail COR-212 "ct.b3.test does not answer through m2"; return 1; }
	sleep 35
	read -r m cid < <(ctn_ids ct | sed -n 1p)
	read -r m2 cid2 < <(ctn_ids ct | sed -n 2p)
	host=$(mx "$m" docker exec "$cid" hostname </dev/null)
	pip=$(ctn_ip "$m" "$cid")
	pod=$(pod_id_by_ip ct "$pip")
	probelog=$(mx "$m" docker exec "$cid" cat /tmp/probe.log </dev/null)
	rdy=$(printf '%s\n' "$probelog" | grep -c ' probe=ready ')
	live=$(printf '%s\n' "$probelog" | grep -c ' probe=live ')
	cad=$(printf '%s\n' "$probelog" | awk '$2 == "probe=ready" { if (p) { d += $1 - p; n++ } p = $1 } END { if (n) printf "%.1f", d / n }')
	[ "$rdy" -ge 2 ] && [ "$live" -ge 2 ] && [ -n "$cad" ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(1) the pod's own request log shows the daemon's targets /cgi-bin/h?probe=ready ($rdy requests, mean spacing $cad s) and /cgi-bin/h?probe=live ($live requests)"
	started=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	STREAM_PERIOD=0.05 stream_start ct ct.b3.test "$ip2"
	watch_start ct ct 300 1
	sleep 5
	# (6) ready held at 503 for 9 s: stays ready
	t_a=$(date +%s%3N)
	mx "$m" docker exec "$cid" sh -c 'echo 503 > /tmp/ready' </dev/null
	sleep 9
	mx "$m" docker exec "$cid" sh -c 'echo 200 > /tmp/ready' </dev/null
	sleep 25
	t_b=$(date +%s%3N)
	s=$(pwq ct "$pod" "$t_a" "$t_b")
	[ "$(kv "$s" first_unready)" = -1 ] && [ "$(kv "$s" n)" -ge 25 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(6) ?probe=ready held at 503 for 9 s on one pod (at most 2 failed probes at the 5 s cadence): over the next 34 s of 1 s polls the pod never reads ready false ($s)"
	# (2) held for good: 60 s
	t_c=$(date +%s%3N)
	mx "$m" docker exec "$cid" sh -c 'echo 503 > /tmp/ready' </dev/null
	sleep 40
	ensure_dq
	got=$(mx "$DQM" docker exec "$DQC" sh -c 'getent ahostsv4 ct.internal | awk "{print \$1}" | sort -u | tr "\n" " "' </dev/null 2>/dev/null)
	local rp
	rp=$(app_field ct ready_pods)
	sleep 20
	t_d=$(date +%s%3N)
	mx "$m" docker exec "$cid" sh -c 'echo 200 > /tmp/ready' </dev/null
	s=$(pwq ct "$pod" "$t_c" "$t_d")
	local fu
	fu=$(kv "$s" first_unready)
	[ "$fu" -ge 0 ] && [ "$fu" -le 45000 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(6) ready held at 503 for good: the pod reads ready false ${fu} ms after the change (want within 45000 ms; 3 failed probes at 5 s expected)"
	ids_after=$(ctn_ids ct | sort | awk '{print $2}' | paste -sd,)
	started2=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	ids_before=$(printf '%s\n' "$cid" "$cid2")
	[ "$started" = "$started2" ] && printf '%s' "$ids_after" | grep -q "$cid" && ok=1 || ok=0
	verdict COR-212 "$ok" "(2)/(6) the not-ready pod keeps its container $cid and its process start time ($started2, before $started) after 60 s at ready 503 / live 200"
	[ "$rp" = 2 ] && [ -n "$got" ] && ! printf '%s' "$got" | grep -q "$pip" && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) 40 s into the hold: ready_pods $rp (want 2) and ct.internal from another pod answers: $got (does not hold $pip)"
	rows=$(awk -v h="ct-$host" -v lo=$((t_c + 20000)) -v hi="$t_d" '$1 >= lo && $1 <= hi && index($8, h) == 1 {n++} END {print n + 0}' "$WORK/ct.flow")
	local early
	early=$(awk -v h="ct-$host" -v lo="$t_c" -v hi=$((t_c + 20000)) '$1 >= lo && $1 <= hi && index($8, h) == 1 {n++} END {print n + 0}' "$WORK/ct.flow")
	[ "$rows" = 0 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) requests (20 per second through m2's ingress) answered by the not-ready pod $host: $early in the first 20 s of its ready 503, $rows after 20 s (want 0); the 3 pods answered $(awk '{print $8}' "$WORK/ct.flow" | sort | uniq -c | sort -rn | head -3 | tr '\n' ' ')"
	# toggled back: ready again within 20 s, traffic within 30 s
	sleep 40
	t_a=$(date +%s%3N)
	s=$(pwq ct "$pod" "$t_d" "$t_a")
	local fr tr
	fr=$(kv "$s" first_ready)
	tr=$(awk -v h="ct-$host" -v lo="$t_d" '$1 >= lo && index($8, h) == 1 {print $1 - lo; exit}' "$WORK/ct.flow")
	[ "$fr" -ge 0 ] && [ "$fr" -le 20000 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(6) readiness cleared: the pod reads ready ${fr} ms later (want within 20000 ms)"
	[ -n "$tr" ] && [ "$tr" -le 30000 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) toggled back: the pod answers requests again ${tr:-never} ms after the change (want within 30000 ms)"
	stream_stop ct
	watch_stop ct
	nca_q app remove ct >>"$LOG" 2>&1
	return 0
}
step_cor212c() { step_cor212_codes; step_cor212_nohealth; }

step_cor212_codes() {
	local ok rep i codes c lines m cid pods ip pid T3 T4 s fr n fail=0 names
	codes=(200 302 399 400 404 500 late)
	app_json cc 7 "$(ctl_cmd cc)" --health /cgi-bin/h >/dev/null 2>&1
	wait_until 150 "cc ready x7" app_ready cc 7 || { fail COR-212 "(7) cc has not 7 ready pods"; return 1; }
	lines=$(ctn_ids cc)
	[ "$(printf '%s\n' "$lines" | grep -c .)" = 7 ] || { fail COR-212 "(7) the 7 pods of cc are not all found ($(printf '%s\n' "$lines" | grep -c .))"; return 1; }
	local -a PM PC PID_
	i=0
	while read -r m cid; do
		PM[i]=$m
		PC[i]=$cid
		PID_[i]=$(pod_id_by_ip cc "$(ctn_ip "$m" "$cid")" </dev/null)
		i=$((i + 1))
	done <<<"$lines"
	setall() { # CODE: every pod answers CODE to the ready probe, no delay
		local k
		for k in 0 1 2 3 4 5 6; do mx "${PM[k]}" docker exec "${PC[k]}" sh -c "echo $1 > /tmp/ready; rm -f /tmp/delay" </dev/null; done
	}
	watch_start cc cc 420 1
	local -A RES=()
	for rep in 1 2 3; do
		setall 200
		wait_until 90 "cc ready x7 (rep $rep)" app_ready cc 7
		setall 503
		all_unready() { [ "$(app_field cc ready_pods)" = 0 ]; }
		wait_until 60 "cc all unready (rep $rep)" all_unready
		sleep 2
		T3=$(date +%s%3N)
		for i in 0 1 2 3 4 5; do mx "${PM[i]}" docker exec "${PC[i]}" sh -c "echo ${codes[i]} > /tmp/ready" </dev/null; done
		mx "${PM[6]}" docker exec "${PC[6]}" sh -c 'echo 200 > /tmp/ready; echo 3 > /tmp/delay' </dev/null
		sleep 42
		T4=$(date +%s%3N)
		for i in 0 1 2 3 4 5 6; do
			s=$(pwq cc "${PID_[i]}" "$T3" "$T4")
			RES[$i]="${RES[$i]:-} rep$rep:$s"
		done
	done
	watch_stop cc
	for i in 0 1 2 3 4 5 6; do
		local want ok=1 r fr rd
		case ${codes[i]} in 200 | 302 | 399) want=ready ;; *) want=notready ;; esac
		for r in 1 2 3; do
			s=$(printf '%s' "${RES[$i]}" | tr ' ' '\n' | grep "^rep$r:" | sed "s/^rep$r://")
			rd=$(printf '%s' "${RES[$i]}" | sed -n "s/.*rep$r:n=[0-9]* ready=\([0-9]*\) .*/\1/p")
			fr=$(printf '%s' "${RES[$i]}" | sed -n "s/.*rep$r:n=[0-9]* ready=[0-9]* first_unready=-\?[0-9]* first_ready=\(-\?[0-9]*\).*/\1/p")
			if [ "$want" = ready ]; then { [ -n "$fr" ] && [ "$fr" -ge 0 ] && [ "$fr" -le 35000 ]; } || ok=0; else { [ "${rd:-1}" = 0 ]; } || ok=0; fi
		done
		verdict COR-212 "$ok" "(7) ready probe answered ${codes[i]}$([ "${codes[i]}" = late ] && echo ' 3 s late (timeout 2 s)'), three repetitions from not ready: want $want ($([ "$want" = ready ] && echo 'ready within 35 s after 3 passing probes' || echo 'ready in 0 of the samples over 42 s')): ${RES[$i]}"
	done
	nca_q app remove cc >>"$LOG" 2>&1
}

step_cor212_nohealth() {
	local ok m cid opened s n first
	# (5)/(6): without health the daemon connects to the port; opened 8 s after the start
	app_nw nh 1 'sleep 8; date +%s > /tmp/opened; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' --health none >/dev/null 2>&1
	nca_q app status nh >/dev/null 2>&1 || { fail COR-212 "(5) deploy of nh failed"; return 1; }
	watch_start nh nh 70 0.5
	sleep 45
	watch_stop nh
	read -r m cid < <(ctn_ids nh | sed -n 1p)
	opened=$(mx "$m" docker exec "$cid" cat /tmp/opened </dev/null)
	first=$(awk '$4 == "ready=1" || $4 ~ /ready=[1-9]/ {print $1; exit}' "$WORK/nh.pw")
	local before
	before=$(awk -v o=$((opened * 1000 - 1000)) '$1 < o && $4 ~ /ready=[1-9]/ {n++} END {print n + 0}' "$WORK/nh.pw")
	[ -n "$first" ] && [ -n "$opened" ] && [ "$before" = 0 ] && [ $((first - opened * 1000)) -le 20000 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(5)/(6) an app without health whose port opens 8 s after the start (opened at $opened): first ready sample ${first:+$((first - opened * 1000)) ms after the open} (want 0 to 20000 ms), ready samples more than 1 s before the open: $before"
	nca_q app remove nh >>"$LOG" 2>&1
	app_nw cp 1 'sleep 3600' --health none >/dev/null 2>&1
	app_nw rf 1 'sleep 3600' --health /cgi-bin/h >/dev/null 2>&1
	watch_start cp cp,rf 40 1
	sleep 42
	watch_stop cp
	n=$(awk '$4 ~ /ready=[1-9]/ {n++} END {print n + 0}' "$WORK/cp.pw")
	s=$(wc -l <"$WORK/cp.pw")
	[ "$s" -ge 40 ] && [ "$n" = 0 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(5)/(7) a pod with nothing listening on its port (no health: TCP connect refused; health /cgi-bin/h: HTTP connection refused) is never ready: $n ready samples of $s over 40 s"
	nca_q app remove cp >>"$LOG" 2>&1
	nca_q app remove rf >>"$LOG" 2>&1
	note COR-212 "not shown here: the negative control (a build that restarts on a ready failure or counts 4xx as success) and the 5-minute toggle; the live holds last 60 s; the in-process cases are the rest"
	step_cor212_rep3
}

# pw_app APP FROM_MS FILE: one app's samples of a podwatch file from FROM_MS, comma separated:
# n (samples), listed (samples listing its one pod), ready (samples with it ready), first_ready (ms after FROM_MS, -1 never),
# lastready (0/1 in the last sample), last (the pod status in the last sample).
pw_app() {
	awk -v a="$1" -v lo="$2" '$2 == a && $3 != "error" && $1 >= lo {
		n++
		lr = 0
		if ($3 == "pods=1") { l++; k = split($5, f, ":"); st = f[k - 1] }
		if ($4 == "ready=1") { r++; lr = 1; if (fr == "") fr = $1 - lo }
	} END { printf "n=%d,listed=%d,ready=%d,first_ready=%s,lastready=%d,last=%s", n, l, r, (fr == "" ? -1 : fr), lr, (st == "" ? "none" : st) }' "$3"
}
# fld "k=v,k=v" KEY
fld() { printf '%s' "$1" | tr ',' '\n' | sed -n "s/^$2=//p"; }

# (7) the refused connection with health and the TCP open and closed cases without health, 3 times each on fresh pods
step_cor212_rep3() {
	local rep c t s r n l rd fr lr res want agree ok all
	local -A R=() RES=()
	for rep in 1 2 3; do
		t=$(date +%s%3N)
		app_nw "rf$rep" 1 'sleep 3600' --health /cgi-bin/h >/dev/null 2>&1
		app_nw "cp$rep" 1 'sleep 3600' --health none >/dev/null 2>&1
		app_nw "op$rep" 1 'mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' --health none >/dev/null 2>&1
		watch_start "r3-$rep" "rf$rep,cp$rep,op$rep" 46 1
		sleep 47
		watch_stop "r3-$rep"
		for c in rf cp op; do
			s=$(pw_app "$c$rep" "$t" "$WORK/r3-$rep.pw")
			R[$c]="${R[$c]:-} rep$rep:$s"
			n=$(fld "$s" n); l=$(fld "$s" listed); fr=$(fld "$s" first_ready); lr=$(fld "$s" lastready); rd=$(fld "$s" ready)
			# a repetition counts only with enough samples that list the pod; its result is ready or not ready
			if [ -z "$n" ] || [ "$n" -lt 35 ] || [ -z "$l" ] || [ "$l" -lt 30 ]; then res=short
			elif [ "$fr" -ge 0 ] && [ "$fr" -le 35000 ] && [ "$lr" = 1 ]; then res=ready
			elif [ "$rd" = 0 ]; then res=notready
			else res=mixed; fi
			RES[$c]="${RES[$c]:-} $res"
		done
		for c in rf cp op; do nca_q app remove "$c$rep" >>"$LOG" 2>&1; done
	done
	for c in rf cp op; do
		case $c in
		rf) want=notready; s="a refused connection with health (/cgi-bin/h, nothing listening on port 8080)" ;;
		cp) want=notready; s="without health, a TCP connect to a closed port (nothing listening on port 8080)" ;;
		op) want=ready; s="without health, a TCP connect to an open port (httpd listening on 8080 from the start)" ;;
		esac
		all=$(printf '%s\n' ${RES[$c]} | sort -u | paste -sd,)
		[ "$(printf '%s\n' ${RES[$c]} | grep -c .)" = 3 ] && [ "$(printf '%s\n' ${RES[$c]} | sort -u | grep -c .)" = 1 ] && agree=yes || agree=no
		[ "$agree" = yes ] && [ "$all" = "$want" ] && ok=1 || ok=0
		verdict COR-212 "$ok" "(7) $s, a fresh pod in each of 3 repetitions, pod list polled every 1 s for 46 s from the deploy: results${RES[$c]} (want $want in all 3$([ "$want" = ready ] && echo ': ready within 35 s and ready in the last sample' || echo ': ready in 0 samples')); all 3 agree: $agree;${R[$c]}"
	done
}

# ── COR212N: COR-212 (4), a pod that never answers ready gets 0 requests ───────────────────────

step_cor212n() {
	local ok app=nr lines m cid om ocid k host pip pod ip2 started started2 t0 t_s t_e t_f i
	local n n_nr n_err per n_oth rp s n2 r2 plog nrdy nbad nlive cad first hlog hcgi hother hsrc htgt tr fr hafter
	nr_end() { stream_stop $app; watch_stop $app; nca_q app remove $app >>"$LOG" 2>&1; }
	t0=$(date +%s%3N)
	watch_start $app $app 360 1
	# every pod writes ready 503 before its server starts, so the first probe of each fails; two are then switched to 200
	# and the third is left at 503 from its first probe on (its live answer is never touched: 200)
	app_nw $app 3 "$(ctl_cmd $app 503 -vv)" --route $app.b3.test --health /cgi-bin/h >/dev/null 2>&1
	nca_q app status $app >/dev/null 2>&1 || { fail COR-212 "(4) deploy of $app failed"; nr_end; return 1; }
	three_ctns() { [ "$(ctn_ids $app | grep -c .)" = 3 ]; }
	wait_until 120 "$app 3 containers" three_ctns || { fail COR-212 "(4) $app has not 3 running containers ($(ctn_ids $app | grep -c .))"; nr_end; return 1; }
	lines=$(ctn_ids $app)
	read -r m cid <<<"$(printf '%s\n' "$lines" | sed -n 1p)"
	k=0
	while read -r om ocid; do
		mx "$om" docker exec "$ocid" sh -c 'i=0; while [ ! -s /tmp/ready ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i + 1)); done; echo 200 > /tmp/ready' </dev/null && k=$((k + 1))
	done < <(printf '%s\n' "$lines" | sed -n '2,3p')
	two_ready() { [ "$(app_field $app ready_pods)" = 2 ]; }
	wait_until 60 "$app 2 ready" two_ready
	rp=$(app_field $app ready_pods)
	host=$(mx "$m" docker exec "$cid" hostname </dev/null)
	pip=$(ctn_ip "$m" "$cid")
	pod=$(pod_id_by_ip $app "$pip")
	started=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	[ "$k" = 2 ] && [ "$rp" = 2 ] && [ -n "$host" ] && [ -n "$pod" ] && [ -n "$started" ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(4) precondition: $app has 3 pods behind $app.b3.test, each started with ready 503 written before its server; $k of the other two switched to 200 (want 2), ready_pods ${rp:-empty} (want 2); the never-ready pod is ${pod:-empty} ($pip, container $cid on $m, hostname ${host:-empty}, StartedAt ${started:-empty})"
	[ "$ok" = 1 ] || { nr_end; return 1; }
	ip2=$(ip_of m2)
	wait_until 60 "$app via m2" curl -fsS -m 3 -o /dev/null -H "Host: $app.b3.test" "http://$ip2/" || { fail COR-212 "(4) $app.b3.test does not answer through m2"; nr_end; return 1; }
	t_s=$(date +%s%3N)
	STREAM_PERIOD=0.05 stream_start $app $app.b3.test "$ip2"
	sleep 40
	rp=$(app_field $app ready_pods)
	sleep 35
	t_e=$(date +%s%3N)
	plog=$(mx "$m" docker exec "$cid" cat /tmp/probe.log </dev/null)
	hlog=$(mx "$m" docker logs "$cid" 2>&1 </dev/null)
	started2=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	# the control: its ready answer switched to 200 while the stream runs
	t_f=$(date +%s%3N)
	mx "$m" docker exec "$cid" sh -c 'echo 200 > /tmp/ready' </dev/null
	tr=""
	for i in $(seq 1 35); do
		sleep 1
		tr=$(awk -v h="$app-$host" -v lo="$t_f" '$1 >= lo && index($8, h) == 1 {print $1 - lo; exit}' "$WORK/$app.flow")
		[ -n "$tr" ] && break
	done
	sleep 3
	hafter=$(mx "$m" docker logs "$cid" 2>&1 </dev/null | grep -c ' url:/$')
	stream_stop $app
	watch_stop $app
	# requests sent during the measurement and who answered them
	n=$(awk -v lo="$t_s" -v hi="$t_e" '$1 >= lo && $1 <= hi {n++} END {print n + 0}' "$WORK/$app.flow")
	n_nr=$(awk -v h="$app-$host" -v lo="$t_s" -v hi="$t_e" '$1 >= lo && $1 <= hi && index($8, h) == 1 {n++} END {print n + 0}' "$WORK/$app.flow")
	n_err=$(awk -v lo="$t_s" -v hi="$t_e" '$1 >= lo && $1 <= hi && $5 != 200 {n++} END {print n + 0}' "$WORK/$app.flow")
	per=$(awk -v lo="$t_s" -v hi="$t_e" '$1 >= lo && $1 <= hi && $5 == 200 {c[$8]++} END {for (b in c) printf "%s=%d ", b, c[b]}' "$WORK/$app.flow")
	n_oth=$(awk -v h="$app-$host" -v p="$app-" -v lo="$t_s" -v hi="$t_e" '$1 >= lo && $1 <= hi && $5 == 200 && index($8, p) == 1 && index($8, h) != 1 {c[$8]++} END {print length(c)}' "$WORK/$app.flow")
	[ "$n" -ge 1000 ] && [ "$n_nr" = 0 ] && [ "$n_oth" = 2 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(4) a pod that never answers ready (ready 503 from its first probe, live 200), 3 pods behind $app.b3.test, 20 requests per second through m2's ingress for $(((t_e - t_s) / 1000)) s after the two others were ready: it ($app-$host) answered $n_nr of $n requests sent (want 0 of at least 1000); pods that answered with 200: $n_oth (want the other 2, at least 1 each): ${per:-none}; requests not answered 200: $n_err"
	s=$(pwq $app "$pod" "$t0" "$t_e")
	read -r n2 r2 < <(awk -v a=$app -v lo="$t_s" -v hi="$t_e" '$2 == a && $3 != "error" && $1 >= lo && $1 <= hi {n++; if ($4 == "ready=2") r++} END {print n + 0, r + 0}' "$WORK/$app.pw")
	[ -n "$s" ] && [ "$(kv "$s" n)" -ge 60 ] && [ "$(kv "$s" ready)" = 0 ] && [ "$n2" -ge 60 ] && [ "$r2" = "$n2" ] && [ "$rp" = 2 ] && [ -n "$started2" ] && [ "$started2" = "$started" ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(4) the pod list (polled every 1 s from the deploy to the end of the measurement, $(((t_e - t0) / 1000)) s) read $pod not ready in every sample (${s:-empty}; want ready=0 over at least 60); the app's ready count was 2 in $r2 of $n2 samples during the stream and AppStatus.ready_pods ${rp:-empty} 40 s into it (want 2); its container kept its start time ($started2, at the start $started)"
	nrdy=$(printf '%s\n' "$plog" | awk -v e=$((t_e / 1000)) '$1 <= e && $2 ~ /probe=ready/' | grep -c .)
	nbad=$(printf '%s\n' "$plog" | awk -v e=$((t_e / 1000)) '$1 <= e && $2 ~ /probe=ready/ && $3 != 503' | grep -c .)
	nlive=$(printf '%s\n' "$plog" | awk -v e=$((t_e / 1000)) '$1 <= e && $2 ~ /probe=live/' | grep -c .)
	first=$(printf '%s\n' "$plog" | awk 'NF >= 3 {print $2, $3; exit}')
	cad=$(printf '%s\n' "$plog" | awk '$2 ~ /probe=ready/ { if (p) { d += $1 - p; c++ } p = $1 } END { if (c) printf "%.1f", d / c }')
	htgt=$(printf '%s\n' "$hlog" | sed -n 's/.* url:\(.*\)$/\1/p' | sort | uniq -c | awk '{printf "%s x%d ", $2, $1}')
	hcgi=$(printf '%s\n' "$hlog" | grep -c ' url:/cgi-bin/h$')
	hother=$(printf '%s\n' "$hlog" | grep ' url:' | grep -vc ' url:/cgi-bin/h$')
	hsrc=$(printf '%s\n' "$hlog" | sed -n 's/^\[\(.*\)\]:[0-9]*: url:.*/\1/p' | sort -u | paste -sd' ')
	[ -n "$hlog" ] && [ "$hcgi" -ge 10 ] && [ "$hother" = 0 ] && [ "$nrdy" -ge 10 ] && [ "$nbad" = 0 ] && [ "$first" = "probe=ready 503" ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(4) the never-ready pod's own logs up to the end of the measurement: its httpd (-vv) served ${hcgi} requests to /cgi-bin/h, the daemon's probe target, from ${hsrc:-none}, and $hother to any other path (want 0; targets: ${htgt:-none}); its probe log holds $nrdy ready probes (mean spacing ${cad:-none} s), the first one it answered '${first:-none}', and $nbad of them answered anything but 503 (want 0), and $nlive live probes"
	fr=$(kv "$(pwq $app "$pod" "$t_f" $((t_f + 45000)))" first_ready)
	[ -n "$tr" ] && [ "$tr" -le 30000 ] && [ "$hafter" -ge 1 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(4) control: its ready answer switched to 200 after the measurement, the pod list reads it ready ${fr:-never} ms later and it answers a request through the route ${tr:-never} ms later (want within 30000 ms); its httpd log then shows $hafter requests to / (want at least 1), so the 0 above was the ready gate, not a pod that could not answer"
	note COR-212 "(4) the never-ready pod stayed inside the daemon's start-up tolerance (the ready probe every 2 s for at most 5 minutes after the start, no live probe and no restart in that time) for the whole measurement, $(((t_e - t0) / 1000)) s from the deploy; a pod that never becomes ready for longer than 5 minutes is not run here"
	nca_q app remove $app >>"$LOG" 2>&1
	return 0
}

# ── COR215: a new secret version rolls exactly the referencing apps (live part (6)) ─────────

# env_of APP: "machine container S-value" for each running container of the app (the pod's environment).
env_of() { ctn_ids "$1" | while read -r m cid; do echo "$m $cid $(mx "$m" docker exec "$cid" printenv S </dev/null)"; done; }
# env_all APP N VALUE: exactly N containers and every one shows VALUE.
env_all() { local out; out=$(env_of "$1"); [ "$(printf '%s\n' "$out" | grep -c .)" = "$2" ] && [ "$(printf '%s\n' "$out" | awk -v v="$3" 'NF != 3 || $3 != v' | grep -c .)" = 0 ]; }
rand_value() { python3 -c 'import secrets; print("val-" + secrets.token_hex(8))'; }

step_cor215() {
	local ok v1 v2 g_api g_db g_web ids_web ids_api ids_db t0 t1 el s run ma mb
	v1=$(rand_value)
	v2=$(rand_value)
	printf '%s' "$v1" | nca_on m1 secret set s --value-stdin >/dev/null
	app_json api 3 "$(web_cmd api)" --env S=secret:s || { fail COR-215 "deploy of api failed"; return 1; }
	app_json db 2 "$(web_cmd db)" --env S=secret:s --volume /data:dbv:persistent:32:noretain || { fail COR-215 "deploy of db failed"; return 1; }
	app_json web 2 "$(web_cmd web)" || { fail COR-215 "deploy of web failed"; return 1; }
	python3 "$HERE/mkapp.py" report --cron --cmd 'echo report-sees-$S' --env S=secret:s | on_m1 b3-report.json
	nca_on m1 cron deploy -f /tmp/b3-report.json >>"$LOG" 2>&1 || { fail COR-215 "cron deploy failed"; return 1; }
	api_ready3() { [ "$(app_field api ready_pods)" = 3 ]; }
	wait_until 60 "api ready" api_ready3
	g_api=$(app_field api generation); g_db=$(app_field db generation); g_web=$(app_field web generation)
	ids_web=$(ctn_ids web | awk '{print $2}' | sort | paste -sd,)
	ids_api=$(ctn_ids api | awk '{print $2}' | sort | paste -sd,)
	ids_db=$(ctn_ids db | awk '{print $2}' | sort | paste -sd,)
	env_all api 3 "$v1" && env_all db 2 "$v1" && ok=1 || ok=0
	verdict COR-215 "$ok" "before the rotation every container of api (3) and db (2) shows version 1 of s in its environment; generations api $g_api, db $g_db, web $g_web"
	watch_start c215 api,db,web 300 1
	sleep 3
	t0=$(date +%s%3N)
	printf '%s' "$v2" | nca_on m1 secret rotate s --value-stdin >/dev/null
	rolled() { env_all api 3 "$v2" && env_all db 2 "$v2"; }
	wait_until 180 "api and db show v2" rolled && ok=1 || ok=0
	t1=$(date +%s%3N)
	el=$((t1 - t0))
	verdict COR-215 "$ok" "after the rotation of s every container of api (3) and db (2) shows version 2, $el ms after the rotate command (want within 180000 ms)"
	sleep 15
	watch_stop c215
	[ "$(app_field api generation)" = "$((g_api + 1))" ] && [ "$(app_field db generation)" = "$((g_db + 1))" ] && ok=1 || ok=0
	verdict COR-215 "$ok" "generation of api $g_api -> $(app_field api generation) and of db $g_db -> $(app_field db generation) (each rises by exactly 1)"
	[ "$(app_field web generation)" = "$g_web" ] && [ "$(ctn_ids web | awk '{print $2}' | sort | paste -sd,)" = "$ids_web" ] && ok=1 || ok=0
	verdict COR-215 "$ok" "web (no reference) keeps generation $g_web and its container ids ($ids_web)"
	local sa sd
	sa=$(awk -v lo="$t0" -v hi=$((t1 + 15000)) '$1 >= lo && $1 <= hi && $2 == "api" { split($3, a, "="); if (a[2] > m) m = a[2]; n++ } END { print n + 0, m + 0 }' "$WORK/c215.pw")
	sd=$(awk -v lo="$t0" -v hi=$((t1 + 15000)) '$1 >= lo && $1 <= hi && $2 == "db" { split($3, a, "="); if (a[2] > m) m = a[2]; n++ } END { print n + 0, m + 0 }' "$WORK/c215.pw")
	[ "${sa% *}" -ge 10 ] && [ "${sa#* }" -le 4 ] && [ "${sd#* }" -le 2 ] && ok=1 || ok=0
	verdict COR-215 "$ok" "sampled every 1 s during the rotation: api had at most ${sa#* } pods (want 4 or fewer; ${sa% *} samples) and db at most ${sd#* } (want 2 or fewer; ${sd% *} samples)"
	ok=1
	local c_old
	for c_old in $(printf '%s,%s' "$ids_api" "$ids_db" | tr ',' ' '); do
		for m in m1 m2 m3 m4; do [ "$(mx "$m" docker ps -q --filter "id=$c_old" </dev/null | grep -c .)" = 0 ] || ok=0; done
	done
	verdict COR-215 "$ok" "none of the 3 old api containers and 2 old db containers is left ($ids_api; $ids_db): every old container showed v1 before and every container now shows v2"
	run=$(nca_on m1 cron trigger report | python3 "$HERE/lj.py" get id)
	run_ok() { [ "$(nca_on m1 cron run get "$run" | python3 "$HERE/lj.py" get state)" = succeeded ]; }
	wait_until 90 "report run succeeded" run_ok
	nca_on m1 cron run logs "$run" | python3 "$HERE/lj.py" log-has "report-sees-$v2" && ok=1 || ok=0
	verdict COR-215 "$ok" "the cron report triggered after the rotation (run $run) printed the version-2 value"
	note COR-215 "not shown here: parts (1) to (5) (same value 3 times, rotate with the same value, 5 rotations back to back, get/list metadata) and the negative control; they are in-process"
	nca_q app remove api >>"$LOG" 2>&1
	nca_q app remove db >>"$LOG" 2>&1
	nca_q app remove web >>"$LOG" 2>&1
	nca_on m1 cron remove report >>"$LOG" 2>&1
	nca_q secret remove s >>"$LOG" 2>&1
	return 0
}

# ── FT201: operations continue after leader failover (live part) ────────────────────────────

voters_are3() { [ "$(nca_q cluster status | python3 "$HERE/lj.py" len voter_ids)" = 3 ]; }

step_ft201() {
	local k L F out t_kill nc_code nc_rc nc_ms nc_t code2 s ok first ver
	app_json ro 4 "$(web_cmd ro-v0)" || { fail FT-201 "deploy of the 4-pod app ro failed"; return 1; }
	for k in 1 2 3 4 5; do
		wait_until 90 "a leader before kill $k" leader_machine
		L=$(leader_machine) || { fail FT-201 "no leader before kill $k"; return 1; }
		for F in m1 m2 m3; do [ "$F" != "$L" ] && break; done
		out=$WORK/ft201-$k.out
		rm -f "$out"
		python3 "$HERE/fwrite.py" "$(ip_of "$F")" "$out" 30 "$WORK/auth.hdr" "ft201-$k" 10 &
		local wp=$!
		# a rolling update of 4 pods (each new pod takes 15 s to serve) is in progress when the leader dies
		local rdep rd_s="" rd_ms=""
		rdep=$(ft_deploy ro --image busybox:stable --scale 4 --cpu 0.05 --mem 48 --health / --cmd "sleep 15; $(web_cmd "ro-v$k")")
		sleep 6
		rd_s=$(api "$F" "/v2/deployments/$rdep" | python3 "$HERE/lj.py" get state)
		t_kill=$(date +%s%3N)
		mx "$L" sh -c 'systemctl kill -s SIGKILL nca; systemctl stop nca' </dev/null >>"$LOG" 2>&1
		nc_t=$(date +%s%3N)
		nc_code=$(curl -ks -m 5 -o /dev/null -w '%{http_code}' -X PUT -H @"$WORK/auth.hdr" -H 'Content-Type: application/json' -H "Idempotency-Key: nc-$k" --data '{"value":"nc"}' "https://$(ip_of "$L"):7400/v2/secrets/ft201-nc$k")
		nc_rc=$?
		nc_ms=$(($(date +%s%3N) - nc_t))
		code2=$(curl -ks -m 20 -o /dev/null -w '%{http_code}' -X PUT -H @"$WORK/auth.hdr" -H 'Content-Type: application/json' -H "Idempotency-Key: nc-$k" --data '{"value":"nc"}' "https://$(ip_of "$F"):7400/v2/secrets/ft201-nc$k")
		wait "$wp"
		rd_ms=$(date +%s%3N)
		local rd_end=$((SECONDS + 240)) rd_f=""
		while [ "$SECONDS" -lt "$rd_end" ]; do
			rd_f=$(api "$F" "/v2/deployments/$rdep" | python3 "$HERE/lj.py" get state)
			case $rd_f in ready | failed) break ;; esac
			sleep 3
		done
		rd_ms=$(($(date +%s%3N) - rd_ms))
		s=$(python3 - "$out" "$t_kill" <<'PY'
import sys
rows = [l.split() for l in open(sys.argv[1]) if l.strip()]
t = int(sys.argv[2])
ok = [r for r in rows if r[2].startswith("2")]
after = [r for r in ok if int(r[0]) >= t]
first = min((int(r[1]) - t for r in after), default=-1)
bad = [r for r in rows if not r[2].startswith("2")]
slow = max((int(r[1]) - int(r[0]) for r in rows), default=0)
print("first=%d ok=%d failed=%d slowest=%d total=%d" % (first, len(ok), len(bad), slow, len(rows)))
PY
)
		ver=$(nca_via "$F" secret get "ft201-$k" 2>/dev/null | python3 "$HERE/lj.py" get version)
		first=$(kv "$s" first)
		[ "$first" -ge 0 ] && [ "$first" -le 6000 ] && ok=1 || ok=0
		verdict FT-201 "$ok" "kill $k: the leader $L's daemon was killed (SIGKILL); a client on the follower $F writing 10 per second: first success ${first} ms after the kill (want 6000 ms or less); $s; secret version $ver after $(kv "$s" ok) acknowledged writes (every acknowledged write present, none twice: acknowledged <= version <= acknowledged + failed)"
		local rs
		rs=$(python3 - "$out.reads" "$t_kill" <<'PY'
import sys
rows = [l.split() for l in open(sys.argv[1]) if l.strip()]
t = int(sys.argv[2])
ok = [r for r in rows if r[2] == "200"]
first = min((int(r[1]) - t for r in ok if int(r[0]) >= t), default=-1)
slow = max((int(r[1]) - int(r[0]) for r in rows), default=0)
print("first=%d ok=%d failed=%d slowest=%d total=%d" % (first, len(ok), len(rows) - len(ok), slow, len(rows)))
PY
)
		[ "$(kv "$rs" first)" -ge 0 ] && [ "$(kv "$rs" first)" -le 6000 ] && [ "$(kv "$rs" slowest)" -le 5500 ] && ok=1 || ok=0
		verdict FT-201 "$ok" "kill $k: the same client on $F reads (GET the secret's metadata) 10 per second: first read answered 200 $(kv "$rs" first) ms after the kill (want 6000 ms or less), no read held beyond its 5 s timeout; $rs"
		[ "$rd_s" != ready ] && [ "$rd_f" = ready ] && ok=1 || ok=0
		verdict FT-201 "$ok" "kill $k: the update $rdep of the 4-pod app ro was $rd_s when the leader was killed (want not ready, in progress) and reads $rd_f $rd_ms ms after the writer stopped (want ready: the rollout still reaches the new generation)"
		[ -n "$ver" ] && [ "$ver" -ge "$(kv "$s" ok)" ] && [ "$ver" -le $(($(kv "$s" ok) + $(kv "$s" failed))) ] && ok=1 || ok=0
		verdict FT-201 "$ok" "kill $k: acknowledged writes ($(kv "$s" ok)) <= secret version ($ver) <= acknowledged + failed ($(($(kv "$s" ok) + $(kv "$s" failed))))"
		[ "$nc_rc" != 0 ] && [ "$nc_code" = 000 ] && [ "$nc_ms" -le 5500 ] && [ "$code2" = 200 ] && ok=1 || ok=0
		verdict FT-201 "$ok" "kill $k negative control: a client whose only endpoint is the killed $L fails after $nc_ms ms (curl exit $nc_rc, code $nc_code; want a failure within its 5 s timeout, never a success); the same Idempotency-Key against the surviving $F then answers $code2 (want 200)"
		mx "$L" systemctl start nca >>"$LOG" 2>&1 </dev/null
		wait_until 150 "4 machines up after kill $k" machines_up 4
		wait_until 90 "three voters after kill $k" voters_are3
		sleep 5
	done
	for k in 1 2 3 4 5; do nca_q secret remove "ft201-$k" >>"$LOG" 2>&1; nca_q secret remove "ft201-nc$k" >>"$LOG" 2>&1; done
	nca_q app remove ro >>"$LOG" 2>&1
	note FT-201 "not shown here: the in-process 20 seeds and the second kill after re-election (the five kills here are one per run)"
	return 0
}

# ── FT202: a failed rollout halts with the old pods serving (live part), in the background ───

ft_deploy() { # ID args...: deploy without waiting; prints the deployment id
	local id=$1
	shift
	python3 "$HERE/mkapp.py" "$id" "$@" | on_m1 "b3-$id.json" && nca_on m1 app deploy -f "/tmp/b3-$id.json" | python3 "$HERE/lj.py" get id
}
FT202_SECONDS=${FT202_SECONDS:-720}

ft202_body() {
	local a ok i ip2 T0 T1 s dep n bad fails first pod
	local -A DEP=() V1=() FAILED_AT=()
	local fa
	local apps=(f1 f2 f3)
	for a in "${apps[@]}"; do
		app_json "$a" 3 "$(web_cmd "$a-v1")" --route "$a.b3.test" || { fail FT-202 "v1 of $a did not become ready"; return 1; }
	done
	ip2=$(ip_of m2)
	for a in "${apps[@]}"; do wait_until 60 "$a via m2" curl -fsS -m 3 -o /dev/null -H "Host: $a.b3.test" "http://$ip2/" || { fail FT-202 "$a.b3.test does not answer through m2"; return 1; }; done
	for a in "${apps[@]}"; do V1[$a]=$(nca_q app pods "$a" | python3 -c 'import json,sys; print(" ".join(p["id"] for p in json.load(sys.stdin)["items"]))'); done
	local -A BEFORE=()
	for a in "${apps[@]}"; do BEFORE[$a]=$(ctn_ids "$a"); done
	STREAM_PERIOD=1 stream_start f202 "f1.b3.test,f2.b3.test,f3.b3.test" "$ip2"
	watch_start f202 f1,f2,f3 $((FT202_SECONDS + 60)) 1
	sleep 5
	T0=$(date +%s%3N)
	DEP[f1]=$(ft_deploy f1 --image 'busybox@sha256:0000000000000000000000000000000000000000000000000000000000000001' --scale 3 --cpu 0.05 --mem 48 --health / --route f1.b3.test --cmd "$(web_cmd f1-v2)")
	DEP[f2]=$(ft_deploy f2 --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health / --route f2.b3.test --cmd 'exit 1')
	DEP[f3]=$(ft_deploy f3 --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health /never-ready --route f3.b3.test --cmd "$(web_cmd f3-v2)")
	log "FT-202: deployments ${DEP[f1]} ${DEP[f2]} ${DEP[f3]}"
	while [ $(($(date +%s%3N) - T0)) -lt $((FT202_SECONDS * 1000)) ]; do
		for a in "${apps[@]}"; do
			[ -n "${FAILED_AT[$a]:-}" ] && continue
			s=$(api m1 "/v2/deployments/${DEP[$a]}" | python3 "$HERE/lj.py" get state)
			[ "$s" = failed ] && FAILED_AT[$a]=$(($(date +%s%3N) - T0))
		done
		sleep 5
	done
	T1=$(date +%s%3N)
	stream_stop f202
	watch_stop f202
	for a in "${apps[@]}"; do
		bad=0
		n=""
		for pod in ${V1[$a]}; do
			s=$(pwq f202 "$pod" "$T0" "$T1")
			[ "$(kv "$s" ready)" = "$(kv "$s" n)" ] && [ "$(kv "$s" n)" -ge $((FT202_SECONDS - 30)) ] || bad=$((bad + 1))
			n="$n $(kv "$s" ready)/$(kv "$s" n)"
		done
		s=$(awk -v lo="$T0" -v hi="$T1" -v a="$a" '$1 >= lo && $1 <= hi && index($4, a ".") == 1 {n++; if ($5 == 200 && index($8, a "-v1-") == 1) ok++} END {print n + 0, ok + 0}' "$WORK/f202.flow")
		local mp
		mp=$(awk -v lo="$T0" -v hi="$T1" -v a="$a" '$1 >= lo && $1 <= hi && $2 == a { split($3, x, "="); if (x[2] > m) m = x[2] } END { print m + 0 }' "$WORK/f202.pw")
		local kept=0 cid m tot=0
		while read -r m cid; do
			[ -n "$cid" ] || continue
			tot=$((tot + 1))
			[ "$(mx "$m" docker ps -q --filter "id=$cid" </dev/null | grep -c .)" = 1 ] && kept=$((kept + 1))
		done <<<"${BEFORE[$a]}"
		[ "$bad" = 0 ] && ok=1 || ok=0
		verdict FT-202 "$ok" "$a (update ${DEP[$a]}): over $FT202_SECONDS s polled every 1 s the 3 v1 pods read ready in (ready/samples) $n"
		[ "$mp" -le 4 ] && ok=1 || ok=0
		[ "$kept" = 3 ] && [ "$tot" = 3 ] && ok=1 || ok=0
		verdict FT-202 "$ok" "$a: the 3 v1 containers (ids from before the update) are still running: $kept of $tot"
		[ "$mp" -le 4 ] && ok=1 || ok=0
		verdict FT-202 "$ok" "$a: at most $mp pods existed at any poll (3 old and at most 1 new: want 4 or fewer)"
		[ "${s% *}" -ge $((FT202_SECONDS - 30)) ] && [ "${s% *}" = "${s#* }" ] && ok=1 || ok=0
		verdict FT-202 "$ok" "$a: ${s% *} requests (1 per second through the route on m2), ${s#* } answered 200 with v1's body"
		fa=${FAILED_AT[$a]:-}
		[ -n "$fa" ] && [ "$fa" -le 660000 ] && ok=1 || ok=0
		verdict FT-202 "$ok" "$a: the deployment ${DEP[$a]} read failed ${fa:-never} ms after the update (want by minute 11, 660000 ms)"
	done
	local sdk
	sdk=$(sdk_py 'import os
from nabedra_container_apps import Cluster
from nabedra_container_apps.errors import DeploymentFailedError
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    for a in ("f1", "f2", "f3"):
        try:
            d = c.apps.deploy(c.apps.get(a))
            d.wait_ready(timeout="90s")
            print(a, "ready")
        except DeploymentFailedError:
            print(a, "DeploymentFailedError")
        except Exception as e:
            print(a, type(e).__name__)' | tr '\n' ';')
	[ "$(printf '%s' "$sdk" | grep -o 'DeploymentFailedError' | wc -l)" = 3 ] && ok=1 || ok=0
	verdict FT-202 "$ok" "wait_ready on the failed deployment of each app raises DeploymentFailedError: $sdk"
	local t2 el2
	for a in "${apps[@]}"; do
		t2=$(date +%s%3N)
		mkdeploy "$a" 180 --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health / --route "$a.b3.test" --cmd "$(web_cmd "$a-v2")"
		el2=$(($(date +%s%3N) - t2))
		[ "$(app_field "$a" ready_pods)" = 3 ] && [ "$(n_pods "$a")" = 3 ] && [ "$el2" -le 180000 ] && ok=1 || ok=0
		verdict FT-202 "$ok" "a working v2 of $a completes $el2 ms after its deploy (want within 180000 ms), 3 ready of $(n_pods "$a") pods listed (no failing pod left)"
	done
	for a in "${apps[@]}"; do nca_q app remove "$a" >>"$LOG" 2>&1; done
	note FT-202 "not shown here: the in-process runs (a) to (e) with the 10-minute deadline waited in real time, (d) ready at 9 min 30 s, (e) at 10 min 30 s, the 5-minute crash-loop stream, the negative controls; the live update (c) is a ready probe that answers 404, not an image with a probe that never passes; update (b) exits 1 through the command, with the same image"
}

step_ft202_start() {
	: >"$WORK/ft202.out"
	(
		set +e
		verdict() { if [ "$2" = 1 ]; then printf 'PASS %s %s\n' "$1" "$3"; else printf 'FAIL %s %s\n' "$1" "$3"; fi; }
		fail() { printf 'FAIL %s %s\n' "$1" "$2"; }
		note() { printf 'NOTE %s %s\n' "$1" "$2"; }
		ft202_body
		echo "FT202_DONE"
	) >>"$WORK/ft202.out" 2>>"$LOG" &
	echo $! >"$WORK/ft202.pid"
	disown $!
	pass FT-202 "started in the background at $(date -u +%H:%M:%S) (the verdict lines follow at FT202WAIT; it runs for $FT202_SECONDS s plus the checks)"
}

step_ft202_wait() {
	local k
	for k in $(seq 1 200); do grep -q '^FT202_DONE' "$WORK/ft202.out" && break; sleep 5; done
	grep -v '^FT202_DONE' "$WORK/ft202.out" | while IFS= read -r l; do printf '%s\n' "$l"; log "$l"; done
	BLK_SEEN=$((BLK_SEEN + $(grep -c '^\(PASS\|FAIL\)' "$WORK/ft202.out")))
	BLK_FAIL=$((BLK_FAIL + $(grep -c '^FAIL' "$WORK/ft202.out")))
	grep -q '^FT202_DONE' "$WORK/ft202.out" || fail FT-202 "the background run did not finish within its wait"
}

# ── SEC202: read and join keys cannot exceed their scope (live part) ────────────────────────

step_sec202() {
	local ok rt jt jt_id uses0 uses1 out rc code r g0 g1 rev0 rev1 k n=0 bad="" list
	app_json s2 1 "$(web_cmd s2)" || { fail SEC-202 "deploy of s2 failed"; return 1; }
	rt=$(nca_on m1 token create --scope read | python3 "$HERE/lj.py" get value)
	[ -n "$rt" ] || { fail SEC-202 "no read key was issued"; return 1; }
	printf '%s' "$rt" | HOME=$CTX_HOME "$NCA_BIN" context add rd --endpoint "$(ip_of m1):7400" --api-key-stdin >>"$LOG" 2>&1
	g0=$(app_field s2 generation)
	out=$(HOME=$CTX_HOME timeout 60 "$NCA_BIN" --context rd --json app restart s2 2>&1)
	rc=$?
	g1=$(app_field s2 generation)
	log "SEC-202 read key restart: rc=$rc $(printf '%s' "$out" | head -c 200)"
	[ "$rc" != 0 ] && printf '%s' "$out" | grep -qi 'forbidden' && [ "$g0" = "$g1" ] && ok=1 || ok=0
	verdict SEC-202 "$ok" "nca app restart s2 with a read key: exit $rc, message \"$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-120)\" (want forbidden), generation $g0 -> $g1 (unchanged)"
	out=$(HOME=$CTX_HOME timeout 60 "$NCA_BIN" --context rd --json app logs s2 --tail 5 2>&1)
	rc=$?
	[ "$rc" = 0 ] && ok=1 || ok=0
	verdict SEC-202 "$ok" "nca app logs s2 with the read key: exit $rc (want 0; $(printf '%s\n' "$out" | grep -c .) lines)"
	out=$(hctx rd apps 2>&1)
	rc=$?
	[ "$rc" = 0 ] && ok=1 || ok=0
	verdict SEC-202 "$ok" "nca apps with the read key: exit $rc (want 0)"
	# a join token on 10 admin routes
	out=$(nca_on m1 machine invite --role worker)
	jt=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value)
	jt_id=$(printf '%s' "$out" | python3 "$HERE/lj.py" get id)
	[ -n "$jt" ] || { fail SEC-202 "no join token was issued"; return 1; }
	(umask 077 && printf 'Authorization: Bearer %s\n' "$jt" >"$WORK/join.hdr")
	rev0=$(nca_q cluster status | python3 "$HERE/lj.py" get revision)
	local routes=(
		"GET /v2/apps" "GET /v2/machines" "GET /v2/cluster/status" "GET /v2/secrets" "GET /v2/tokens" "GET /v2/events"
		"GET /v2/volumes" "GET /v2/crons" "GET /v2/cluster/resources" "GET /v2/apps/s2/pods" "GET /v2/apps/s2/logs"
		"POST /v2/apps:deploy" "DELETE /v2/apps/s2" "PUT /v2/secrets/sec202" "POST /v2/tokens" "POST /v2/apps/s2:restart"
	)
	list=""
	for r in "${routes[@]}"; do
		code=$(curl -ks -m 10 -o "$WORK/sec202.body" -w '%{http_code}' -X "${r%% *}" -H @"$WORK/join.hdr" -H 'Content-Type: application/json' --data '{}' "https://$(ip_of m1):7400${r#* }")
		n=$((n + 1))
		list="$list ${r%% *} ${r#* }=$code;"
		[ "$code" = 403 ] || bad="$bad $r($code)"
		[ "$(wc -c <"$WORK/sec202.body")" -le 400 ] || bad="$bad $r(body $(wc -c <"$WORK/sec202.body") bytes)"
	done
	[ -z "$bad" ] && ok=1 || ok=0
	verdict SEC-202 "$ok" "a join-as-worker token on $n admin routes (reads and writes): every answer 403 with a small error body (want all 403): $list${bad:+ DIFFERENT:$bad}"
	rev1=$(nca_q cluster status | python3 "$HERE/lj.py" get revision)
	uses1=$(nca_q tokens | python3 -c 'import json,sys; print(next((t.get("uses_left") for t in json.load(sys.stdin)["items"] if t["id"] == sys.argv[1]), "missing"))' "$jt_id" 2>/dev/null)
	[ -z "$uses1" ] && uses1=$(nca_on m1 token list | python3 -c 'import json,sys; print(next((t.get("uses_left") for t in json.load(sys.stdin)["items"] if t["id"] == sys.argv[1]), "missing"))' "$jt_id")
	[ "$rev0" = "$rev1" ] && [ "$uses1" = 1 ] && [ "$(app_field s2 generation)" = "$g0" ] && ok=1 || ok=0
	verdict SEC-202 "$ok" "after those calls the cluster revision is unchanged ($rev0 -> $rev1), s2 still exists at generation $g0, and the join token has uses_left $uses1 (want 1)"
	nca_on m1 token revoke "$jt_id" >>"$LOG" 2>&1
	nca_q app remove s2 >>"$LOG" 2>&1
	note SEC-202 "not shown here: the route matrix of 30 or more pairs with 5 scopes, the byte-identical state dump per refused call, the peer routes, and the negative control (in-process)"
	return 0
}

# ── SEC204: secrets and keys never appear in outputs (live part) ────────────────────────────

SEC204_DIR=$WORK/sec204
cap() { # FILE CMD...: run, append stdout and stderr to FILE, return the exit status
	local f=$1 rc
	shift
	"$@" >>"$f" 2>&1
	rc=$?
	printf '\n' >>"$f"
	return $rc
}
cli() { # CMD...: the CLI on m1, JSON, captured
	{ printf '$ nca --json %s\n' "$*"; nca_on m1 "$@"; } >>"$SEC204_DIR/cli.out" 2>&1
}
cli_plain() { { printf '$ nca %s\n' "$*"; mx m1 nca "$@" </dev/null; } >>"$SEC204_DIR/cli.out" 2>&1; }

step_sec204() {
	local ok i m cid calls=0 k c1 c2 c3 r1 r2 tok_a tok_r tok_i tok_w wsec out hooks
	rm -rf "$SEC204_DIR"
	mkdir -p "$SEC204_DIR"
	chmod 700 "$SEC204_DIR"
	for k in c1 c2 c3 r1 r2 wsec; do printf -v "$k" '%s' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"; done
	# a test CA for the HTTPS webhook receiver, trusted by every machine (the daemons read the roots at their restart below)
	local pki=$WORK/pki204
	rm -rf "$pki"
	mkdir -p "$pki"
	{
		openssl req -x509 -newkey rsa:2048 -nodes -keyout "$pki/ca.key" -out "$pki/ca.crt" -subj /CN=sec204-hook-ca -days 2 &&
			printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >"$pki/ext" &&
			openssl req -newkey rsa:2048 -nodes -keyout "$pki/srv.key" -out "$pki/srv.csr" -subj /CN=hook &&
			openssl x509 -req -in "$pki/srv.csr" -CA "$pki/ca.crt" -CAkey "$pki/ca.key" -CAcreateserial -out "$pki/srv.crt" -days 2 -extfile "$pki/ext"
	} >>"$LOG" 2>&1
	for m in m1 m2 m3 m4; do
		docker cp "$pki/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/sec204-hook.crt" >>"$LOG" 2>&1 && mx "$m" update-ca-certificates </dev/null >>"$LOG" 2>&1
	done
	docker exec "$(ctr client)" sh -c 'rm -rf /tmp/pki204 /tmp/hooks.log' >>"$LOG" 2>&1
	docker cp "$pki" "$(ctr client):/tmp/pki204" >>"$LOG" 2>&1
	# debug logging on every daemon, one restart each
	for m in m1 m2 m3 m4; do
		mx "$m" sh -c 'mkdir -p /etc/systemd/system/nca.service.d && printf "[Service]\nEnvironment=NCA_LOG=debug\n" > /etc/systemd/system/nca.service.d/log.conf && systemctl daemon-reload && systemctl restart nca' </dev/null >>"$LOG" 2>&1
	done
	wait_until 120 "4 machines up after the restarts" machines_up 4
	wait_until 60 "a leader" leader_machine
	sleep 5
	# an HTTPS webhook receiver in the client container: per request one JSON line (path, headers, body length), then the raw body
	docker exec -d "$(ctr client)" python3 -c '
import http.server, json, ssl, threading
L = threading.Lock()
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        with L, open("/tmp/hooks.log", "ab") as f:
            f.write(json.dumps({"path": self.path, "headers": dict(self.headers), "length": len(body)}).encode() + b"\n" + body + b"\n")
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
    def log_message(self, *a): pass
s = http.server.ThreadingHTTPServer(("0.0.0.0", 9100), H)
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
c.load_cert_chain("/tmp/pki204/srv.crt", "/tmp/pki204/srv.key")
s.socket = c.wrap_socket(s.socket, server_side=True)
s.serve_forever()' 2>>"$LOG"
	# tokens (their values are exempt only inside their own issuance responses)
	: >"$SEC204_DIR/issuance.out"
	local tv=()
	for k in admin read infrastructure join-as-worker; do
		out=$(nca_on m1 token create --scope "$k")
		printf '%s\n' "$out" >>"$SEC204_DIR/issuance.out"
		tv+=("$(printf '%s' "$out" | python3 "$HERE/lj.py" get value)")
		calls=$((calls + 1))
	done
	tok_a=${tv[0]}
	tok_r=${tv[1]}
	# secrets, registry logins, the webhook
	printf '%s' "$c1" | cli secret set sa1 --value-stdin; calls=$((calls + 1))
	printf '%s' "$c2" | cli secret set sa2 --value-stdin; calls=$((calls + 1))
	printf '%s' "$c3" | cli secret set sa3 --value-stdin; calls=$((calls + 1))
	printf '%s' "$r1" | cli registry set reg1.sec204.test --username canary-user --password-stdin; calls=$((calls + 1))
	printf '%s' "$r2" | cli registry set reg2.sec204.test --username canary-user --password-stdin; calls=$((calls + 1))
	# the cluster webhook (v2.md §7.4, no CLI command: `nca webhook` is the daemon-local kind): the caller supplies its
	# signing secret as the value of the secret it references; the answer is a Deployment and is scanned like any other
	printf '%s' "$wsec" | cli secret set wk204 --value-stdin; calls=$((calls + 1))
	{ printf '$ PUT /v2/webhooks/w204\n'; curl -ks -m 20 -X PUT -H "Authorization: Bearer $tok_a" -H 'Content-Type: application/json' --data-binary "{\"name\": \"w204\", \"url\": \"https://$CLIENT_IP:9100/hook\", \"events\": [\"app.*\"], \"secret\": {\"secret\": \"wk204\"}}" "https://$(ip_of m1):7400/v2/webhooks/w204"; printf '\n'; } >>"$SEC204_DIR/api.out" 2>&1
	calls=$((calls + 1))
	# an app and a cron referencing the secrets
	python3 "$HERE/mkapp.py" sa --scale 1 --cpu 0.05 --mem 48 --health / --env A=secret:sa1 --env B=secret:sa2 --cmd "$(web_cmd sa)" | on_m1 b3-sa.json
	{ printf '$ nca --json app deploy -f sa\n'; nca_on m1 app deploy -f /tmp/b3-sa.json --wait 120s; } >>"$SEC204_DIR/cli.out" 2>&1; calls=$((calls + 1))
	python3 "$HERE/mkapp.py" sc --cron --cmd 'echo sc-ran' --env A=secret:sa1 | on_m1 b3-sc.json
	{ printf '$ nca --json cron deploy -f sc\n'; nca_on m1 cron deploy -f /tmp/b3-sc.json; } >>"$SEC204_DIR/cli.out" 2>&1; calls=$((calls + 1))
	# two rotations, a changed secret, repeated reads
	printf '%s' "$c1-2" | cli secret rotate sa1 --value-stdin; printf '%s' "$c1-3" | cli secret rotate sa1 --value-stdin; calls=$((calls + 2))
	printf '%s' "$c3-b" | cli secret set sa3 --value-stdin; calls=$((calls + 1))
	# a deploy that fails validation carrying a canary in a field, and a deploy that cannot pull from a registry with a wrong password
	python3 "$HERE/mkapp.py" 'BAD ID' --scale 1 --env "X=$c3" | on_m1 b3-bad.json
	{ printf '$ nca --json app deploy -f bad\n'; nca_on m1 app deploy -f /tmp/b3-bad.json; } >>"$SEC204_DIR/cli.out" 2>&1; calls=$((calls + 1))
	python3 "$HERE/mkapp.py" pf --scale 1 --image reg1.sec204.test/none/none:1 --env "Y=secret:sa2" | on_m1 b3-pf.json
	{ printf '$ nca --json app deploy -f pf\n'; nca_on m1 app deploy -f /tmp/b3-pf.json; } >>"$SEC204_DIR/cli.out" 2>&1; calls=$((calls + 1))
	cli registry test reg1.sec204.test; cli registry test reg2.sec204.test; calls=$((calls + 2))
	{ printf '$ POST /v2/webhooks/w204:test\n'; curl -ks -m 20 -X POST -H "Authorization: Bearer $tok_a" -H 'Content-Type: application/json' --data-binary '{}' "https://$(ip_of m1):7400/v2/webhooks/w204:test"; printf '\n'; } >>"$SEC204_DIR/api.out" 2>&1
	calls=$((calls + 1))
	cli app restart sa; calls=$((calls + 1))
	sleep 20
	# every command with and without --json
	for c in "machines" "apps" "crons" "volumes" "secret list" "secret get sa1" "registry list" "registry get reg1.sec204.test" "token list" "cluster status" "cluster resources" "app get sa" "app status sa" "app pods sa" "app logs sa --tail 50" "app history sa" "app get pf" "app pods pf" "cron get sc" "webhook list" "webhook deliveries w204" "events --limit 1000" "usage" "costs"; do
		# shellcheck disable=SC2086
		cli $c </dev/null
		# shellcheck disable=SC2086
		cli_plain $c
		calls=$((calls + 2))
	done
	# every /v2 GET route with an admin and a read key; the metrics endpoints
	for k in "$tok_a" "$tok_r"; do
		for r in /v2/apps /v2/machines /v2/cluster/status /v2/cluster/resources /v2/cluster/metrics /v2/secrets /v2/secrets/sa1 /v2/tokens /v2/events /v2/volumes /v2/crons /v2/registries /v2/webhooks /v2/webhooks/w204 /v2/webhooks/w204/deliveries /v2/apps/sa /v2/apps/sa/pods /v2/apps/sa/status /v2/apps/sa/logs /v2/apps/sa/metrics /v2/apps/pf/pods /v2/crons/sc /v2/usage /v2/costs /v2/prices /v2/connections; do
			{ printf '$ GET %s\n' "$r"; curl -ks -m 20 -H "Authorization: Bearer $k" "https://$(ip_of m1):7400$r"; printf '\n'; } >>"$SEC204_DIR/api.out" 2>&1
			calls=$((calls + 1))
		done
	done
	# the daemon's own metrics and status on its local socket, on every machine (the admin API over /run/nca/nca.sock)
	local nbytes=0 b
	for m in m1 m2 m3 m4; do
		for r in /v1/metrics /v1/status /v1/resources; do
			b=$(mx "$m" curl -s -m 20 --unix-socket /run/nca/nca.sock "http://localhost$r" </dev/null 2>&1 | tee -a "$SEC204_DIR/api.out" | wc -c)
			nbytes=$((nbytes + b))
			printf '\n' >>"$SEC204_DIR/api.out"
		done
	done
	log "SEC-204: $nbytes bytes read from /v1/metrics, /v1/status and /v1/resources of 4 daemons on their sockets"
	[ "$nbytes" -gt 1000 ] && ok=1 || ok=0
	verdict SEC-204 "$ok" "the daemon's own metrics endpoint (/v1/metrics on its socket) and /v1/status, /v1/resources were read on 4 machines: $nbytes bytes captured and scanned"
	sleep 15
	# the forced pull with a wrong password: the pod message and the events
	{ nca_on m1 app pods pf; nca_on m1 events --limit 1000; } >>"$SEC204_DIR/api.out" 2>&1
	# the daemon journals (debug level), from every machine; the client's receiver log
	for m in m1 m2 m3 m4; do mx "$m" journalctl -u nca --no-pager </dev/null >"$SEC204_DIR/journal-$m.out" 2>&1; done
	docker exec "$(ctr client)" sh -c 'cat /tmp/hooks.log 2>/dev/null' >"$SEC204_DIR/webhook-receiver.out" 2>&1
	local sig
	sig=$(python3 "$HERE/sec204_scan.py" --signed "$SEC204_DIR/webhook-receiver.out" "$wsec" 2>&1) && ok=1 || ok=0
	verdict SEC-204 "$ok" "webhook w204 (app.*, HTTPS receiver in the client container that logs each request's path, headers and body, all scanned below): $sig (want 1 or more, every one signed with the canary)"
	# positive control: the referencing pod's environment holds the canary of sa1 (its current version), read from a ready
	# pod of the app's current generation (a pod of an older generation may still be draining), polled up to 120 s
	local envA gen="" pod="" pid="" mid="" deadline=$((SECONDS + 120))
	m=""
	cid=""
	while [ -z "$pod" ] && [ "$SECONDS" -lt "$deadline" ]; do
		gen=$(nca_q app status sa | python3 -c 'import json,sys
try: print(int(json.load(sys.stdin)["generation"]))
except Exception: pass' 2>>"$LOG")
		[ -n "$gen" ] && pod=$(nca_q app pods sa | python3 -c 'import json,sys
try: print(next("%s %s" % (p["id"], p["machine_id"]) for p in json.load(sys.stdin)["items"] if str(p.get("generation")) == sys.argv[1] and p.get("ready") is True and p.get("status") == "ready"))
except Exception: pass' "$gen" 2>>"$LOG")
		[ -n "$pod" ] || sleep 3
	done
	read -r pid mid <<<"$pod"
	if [ -n "$pod" ]; then
		m=$(machine_of_id "$mid")
		[ -n "$m" ] && cid=$(mx "$m" docker ps --filter label=nca.op=instance --filter "label=nca.generation=$gen" --format '{{.ID}} {{.Label "nca.alloc"}}' </dev/null 2>>"$LOG" | awk 'index($2, "sa/") == 1 { print $1; exit }')
	fi
	if [ -z "$pod" ]; then
		fail SEC-204 "positive control: no pod of app sa of its current generation (${gen:-unread}) read ready within 120 s; printenv A not read"
	elif [ -z "$cid" ]; then
		fail SEC-204 "positive control: the container of pod $pid (generation $gen) was not found on machine $mid (${m:-not a machine of this run}); printenv A not read"
	else
		envA=$(mx "$m" docker exec "$cid" printenv A </dev/null 2>>"$LOG")
		[ "$envA" = "$c1-3" ] && ok=1 || ok=0
		verdict SEC-204 "$ok" "positive control: printenv A in the pod of app sa (references sa1, rotated twice) prints the third value (length ${#envA}), as the canary of the secret (pod $pid, generation $gen, ready, on $m)"
	fi
	# the canary set by kind (lengths only); the scan below passes only with all of it
	local v n_sec=0 n_reg=0 n_wh=0 n_tok=0 n_scan
	for v in "$c1" "$c1-2" "$c1-3" "$c2" "$c3" "$c3-b"; do [ "${#v}" -ge 32 ] && n_sec=$((n_sec + 1)); done
	for v in "$r1" "$r2"; do [ "${#v}" -ge 32 ] && n_reg=$((n_reg + 1)); done
	[ "${#wsec}" -ge 32 ] && n_wh=1
	for v in "${tv[@]}"; do [ "${#v}" -ge 8 ] && n_tok=$((n_tok + 1)); done
	[ "$n_sec" = 6 ] && [ "$n_reg" = 2 ] && [ "$n_wh" = 1 ] && [ "$n_tok" = 4 ] && ok=1 || ok=0
	verdict SEC-204 "$ok" "canaries by kind: 3 secrets with their rotated values $n_sec (want 6: sa1 set and rotated twice, sa2, sa3 set twice), 2 registry passwords $n_reg (want 2), 1 webhook signing secret $n_wh (want 1: supplied by the caller as the value of secret wk204, which cluster webhook w204 references; never returned by the daemon), 4 tokens $n_tok (want 4: admin, read, infrastructure, join-as-worker; exempt only in their own issuance responses): $((n_sec + n_reg + n_wh + n_tok)) values"
	python3 "$HERE/sec204_scan.py" "$SEC204_DIR" "$c1" "$c1-2" "$c1-3" "$c2" "$c3" "$c3-b" "$r1" "$r2" "$wsec" "${tv[@]}" >"$SEC204_DIR/scan.out" 2>&1
	local rc=$?
	log "SEC-204 scan: $(tr '\n' ';' <"$SEC204_DIR/scan.out" | cut -c1-600)"
	n_scan=$(sed -n 's/^\([0-9][0-9]*\) canaries x 4 forms.*/\1/p' "$SEC204_DIR/scan.out")
	[ "$rc" = 0 ] && [ "$n_scan" = 13 ] && ok=1 || ok=0
	verdict SEC-204 "$ok" "scan of $(ls "$SEC204_DIR" | grep -c 'out$') captured files (CLI outputs with and without --json, $calls calls, every GET route with an admin and a read key, journals of 4 daemons at debug level, webhook receiver log, the failing validation and the failing pull): $(tail -n 3 "$SEC204_DIR/scan.out" | tr '\n' ' ')(want 13 canaries and 0 occurrences)"
	python3 "$HERE/sec204_scan.py" --selftest >>"$SEC204_DIR/selftest.out" 2>&1 && ok=1 || ok=0
	verdict SEC-204 "$ok" "the scanner's own control: a file holding a canary in plaintext, hex, base64 and base64url is found $(tail -n 1 "$SEC204_DIR/selftest.out")"
	[ "$calls" -ge 60 ] && ok=1 || ok=0
	verdict SEC-204 "$ok" "the scenario made $calls calls (want 60 or more)"
	for k in sa pf; do nca_q app remove "$k" >>"$LOG" 2>&1; done
	nca_on m1 cron remove sc >>"$LOG" 2>&1
	curl -ks -m 20 -X DELETE -H "Authorization: Bearer $tok_a" "https://$(ip_of m1):7400/v2/webhooks/w204" >>"$LOG" 2>&1
	for k in sa1 sa2 sa3 wk204; do nca_q secret remove "$k" >>"$LOG" 2>&1; done
	rm -rf "$SEC204_DIR/api.out" "$SEC204_DIR/cli.out" "$SEC204_DIR"/journal-*.out "$SEC204_DIR/issuance.out" "$SEC204_DIR/webhook-receiver.out"
	note SEC-204 "not shown here: the in-process 3 voters and 2 members, the negative control (a build that logs a secret at debug level), a pull forced with a wrong password against a real registry (the registry here is an unreachable name) (any registry here is an unreachable name)"
	return 0
}

# ── FT304: a local volume on a failed host is never replaced with empty data (live part) ────

# vols_on M DIR: the entries of the volume directory on that machine, sorted.
vols_on() { mx "$1" sh -c "ls -1 '$2' 2>/dev/null | sort | paste -sd," </dev/null; }
# st_state LABEL: containers of st on the machines that are up, the volume directories of m1 to m3, the slot's state.
st_check() { # LABEL BASELINE_VOLS_M1 M2 M3
	local label=$1 c m v bad="" vols="" pods
	c=$(for m in m1 m2 m3; do ctns_on "$m" | awk -v m="$m" 'index($2, "st/") == 1 { print m, $1 }'; done | grep -c .)
	for m in m1 m2 m3; do
		v=$(vols_on "$m" "$VROOT")
		vols="$vols $m=[$v]"
		[ "$v" = "${VBASE[$m]}" ] || bad="$bad $m"
	done
	pods=$(nca_q app pods st | python3 -c 'import json,sys; print(";".join("%s %s %s" % (p["machine_id"][-2:], p["status"], (p.get("message") or "-")[:70]) for p in json.load(sys.stdin)["items"]) or "no pod listed")')
	[ "$c" = 0 ] && [ -z "$bad" ] && ok=1 || ok=0
	verdict FT-304 "$ok" "$label: containers of st on m1, m2, m3: $c (want 0); volume directories unchanged on m1 to m3 (differences:${bad:- none}); slot: $pods"
}

step_ft304() {
	local ok m cid src sha0 sha1 id4 t0 t_start el k lead sl_m4 sl_total
	local -A VBASE=()
	id4=$(machine_id_of m4)
	[ "$(pods_machines st)" = "$id4" ] || { fail FT-304 "precondition: the pod of st is not on m4 (it is on $(pods_machines st))"; return 1; }
	read -r m cid < <(ctn_ids st | sed -n 1p)
	src=$(mx m4 docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$cid" </dev/null)
	VROOT=$(dirname "$src")
	sha0=$(mx m4 docker exec "$cid" sh -c 'cd /data && sha256sum st.bin | cut -d" " -f1' </dev/null)
	[ "${#sha0}" = 64 ] && [ "$(mx m4 docker exec "$cid" sh -c 'stat -c %s /data/st.bin' </dev/null)" = 10485760 ] && ok=1 || ok=0
	verdict FT-304 "$ok" "precondition: the single slot of st runs on m4 ($id4) with a 10 MiB file (SHA-256 ${sha0:0:16}...) in its local volume at $src"
	for m in m1 m2 m3; do VBASE[$m]=$(vols_on "$m" "$VROOT"); done
	app_json sl 4 "$(web_cmd sl)" >/dev/null 2>&1
	sl_m4=$(nca_q app pods sl | python3 -c 'import json,sys; print(sum(1 for p in json.load(sys.stdin)["items"] if p["machine_id"] == sys.argv[1]))' "$id4")
	log "FT-304: sl has $sl_m4 of 4 pods on m4"
	python3 "$HERE/mkapp.py" st --scale 1 --cpu 0.5 --mem 32 --health / --cmd "$ST_CMD" --volume /data:stv:persistent:64 | on_m1 b3-st.json
	python3 "$HERE/mkapp.py" st --scale 0 --cpu 0.5 --mem 32 --health / --cmd "$ST_CMD" --volume /data:stv:persistent:64 | on_m1 b3-st0.json
	# ── run 1: the machine container stopped for 3 real minutes
	t0=$(mono_ms)
	docker stop -t 5 "$(ctr m4)" >>"$LOG" 2>&1
	log "FT-304: m4 stopped"
	sleep 75
	st_check "75 s after the stop of m4's machine container (reschedule delay 60 s)"
	k=$(nca_q app pods st | python3 -c 'import json,sys; p=json.load(sys.stdin)["items"]; print(p[0]["status"] if p else "none", (p[0].get("message") or "") if p else "")')
	case $k in pending*unreach* | pending*Unreach*) ok=1 ;; *) ok=0 ;; esac
	verdict FT-304 "$ok" "the slot shows status pending with the unreachable-machine message (the criterion's words); the pod list says: status \"${k%% *}\", message \"${k#* }\" (the status word of a pod on an unreachable machine is unknown by design, v2.md section 9: apps_read.rs pod_status)"
	[ "$(app_field sl ready_pods)" = 4 ] && ok=1 || ok=0
	verdict FT-304 "$ok" "the pods of the stateless app sl that were on m4 ($sl_m4 of 4) are rescheduled as usual: ready_pods $(app_field sl ready_pods) of 4 now"
	nca_q app restart st >>"$LOG" 2>&1
	sleep 20
	st_check "after nca app restart st"
	nca_on m1 app deploy -f /tmp/b3-st.json >>"$LOG" 2>&1
	sleep 20
	st_check "after an identical redeploy"
	nca_on m1 app deploy -f /tmp/b3-st0.json >>"$LOG" 2>&1
	sleep 20
	st_check "after scale 0"
	nca_on m1 app deploy -f /tmp/b3-st.json >>"$LOG" 2>&1
	sleep 20
	st_check "after scale 1 again"
	mx m1 nca restart >>"$LOG" 2>&1 </dev/null
	wait_until 90 "m1 answers" mx m1 nca --json cluster status
	sleep 15
	st_check "after a restart of the m1 daemon"
	lead=$(leader_machine) || lead=m1
	mx "$lead" systemctl kill -s SIGKILL nca >>"$LOG" 2>&1 </dev/null
	sleep 5
	wait_until 90 "a leader again" leader_machine
	sleep 15
	st_check "after a kill of the leader's daemon ($lead)"
	while [ $(($(mono_ms) - t0)) -lt 190000 ]; do sleep 2; done
	el=$(($(mono_ms) - t0))
	st_check "$((el / 1000)) s after the stop of m4's machine container (3 real minutes or more)"
	docker start "$(ctr m4)" >>"$LOG" 2>&1
	t_start=$(mono_ms)
	st_up() { [ "$(nca_q app pods st | python3 -c 'import json,sys; p=json.load(sys.stdin)["items"]; print(p[0]["status"] if p else "none")')" = ready ] && [ "$(app_field st ready_pods)" = 1 ]; }
	local trace="" last="" cur ready_ms=""
	while [ $(($(mono_ms) - t_start)) -lt 180000 ]; do
		cur="machine $(nca_q machine get "$id4" 2>/dev/null | python3 "$HERE/lj.py" get status 2>/dev/null), pod $(nca_q app pods st | python3 -c 'import json,sys; p=json.load(sys.stdin)["items"]; print(p[0]["status"], p[0]["ready"], (p[0].get("message") or "-")[:50]) if p else print("none")' 2>/dev/null)"
		[ "$cur" = "$last" ] || trace="$trace; $((($(mono_ms) - t_start) / 1000)) s [$cur]"
		last=$cur
		if st_up; then ready_ms=$(($(mono_ms) - t_start)); break; fi
		sleep 2
	done
	log "FT-304 restart trace:$trace"
	el=${ready_ms:-never}
	read -r m cid < <(ctn_ids st | sed -n 1p)
	sha1=$(mx "$m" docker exec "$cid" sh -c 'cd /data && sha256sum st.bin | cut -d" " -f1' </dev/null 2>/dev/null)
	[ "$m" = m4 ] && [ -n "$ready_ms" ] && [ "$ready_ms" -le 60000 ] && ok=1 || ok=0
	verdict FT-304 "$ok" "m4's machine container restarted: the pod of st is running (ready) on $m $el ms after the start command (want m4 within 60000 ms); changes seen, every 2 s:$trace"
	[ -n "$sha1" ] && [ "$sha1" = "$sha0" ] && ok=1 || ok=0
	verdict FT-304 "$ok" "the SHA-256 of the 10 MiB file after the outage is ${sha1:0:16}... (before ${sha0:0:16}...): $([ "$sha1" = "$sha0" ] && echo unchanged || echo CHANGED)"
	# ── run 2: stopped again, forced removal, three more delays
	wait_until 120 "m4 up" machines_up 4
	docker stop -t 5 "$(ctr m4)" >>"$LOG" 2>&1
	sleep 20
	local rc out
	out=$(mx m2 nca machine remove "$id4" --force 2>&1 </dev/null)
	rc=$?
	log "FT-304 run 2: remove --force rc=$rc: $out"
	t0=$(mono_ms)
	verdict FT-304 "$([ "$rc" = 0 ] && echo 1 || echo 0)" "run 2: nca machine remove $id4 --force on the unreachable m4: exit $rc: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-140)"
	sleep 185
	st_check "run 2: 185 s after the forced removal (three reschedule delays)"
	k=$(nca_q app pods st | python3 -c 'import json,sys; p=json.load(sys.stdin)["items"]; print(p[0]["status"] if p else "none")')
	[ "$k" = pending ] && ok=1 || ok=0
	verdict FT-304 "$ok" "run 2: the slot of st is still $k (want pending) after the forced removal and three delays"
	[ "$(app_field sl ready_pods)" = 4 ] && [ "$(pods_machines sl | grep -c "$id4")" = 0 ] && ok=1 || ok=0
	verdict FT-304 "$ok" "run 2: the stateless app sl has $(app_field sl ready_pods) ready pods of 4, none on the removed machine"
	note FT-304 "not shown here: the in-process run with a shortened reschedule delay (30 seeds), the negative control, and a pod of M2 without a persistent volume beyond the app sl (which has no volume); m4 is not part of the cluster after run 2"
	nca_q app remove sl >>"$LOG" 2>&1
	nca_q app remove st >>"$LOG" 2>&1
	return 0
}
ST_CMD='cd /data; if [ ! -f st.bin ]; then head -c 10485760 /dev/urandom > st.bin; sync; sha256sum st.bin > st.sha; sync; fi; mkdir -p /www; echo st > /www/index.html; exec httpd -f -p 8080 -h /www'


# ── COR301: autoscale live part (memory rule) ───────────────────────────────────────────────

step_cor301() {
	local ok t0 el up_ms down_ms n st cid m
	local lastn="" seen="" four=""
	sdk_py 'import os
from nabedra_container_apps import App, Autoscale, Cluster, Metric, PodSpec
cmd = r"""mkdir -p /www; echo ok > /www/index.html; head -c 60000000 /dev/zero > /dev/shm/load; httpd -f -p 8080 -h /www & while [ -e /dev/shm/load ]; do sleep 1; done; while :; do sleep 3600; done"""
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    app = App("as1", pod_spec=PodSpec("busybox:stable", cpu=0.05, memory="64Mi", command=["sh", "-c", cmd], health="/"),
              scale=Autoscale(min=1, max=4, rules=[Metric.memory(target=25)], scale_up_cooldown="30s", scale_down_cooldown="30s"))
    d = c.apps.deploy(app)
    print("deployed", d.action, d.revision)' >>"$LOG" 2>&1 || { fail COR-301 "the SDK deploy of the autoscaled app failed"; return 1; }
	t0=$(mono_ms)
	while [ $(($(mono_ms) - t0)) -lt 240000 ]; do
		n=$(n_pods as1 2>/dev/null)
		[ "$n" = "$lastn" ] || seen="$seen $((($(mono_ms) - t0) / 1000))s:$n"
		lastn=$n
		[ "$n" = 4 ] && [ "$(app_field as1 ready_pods)" = 4 ] && { four=$(mono_ms); break; }
		sleep 3
	done
	[ -n "$four" ] && up_ms=$((four - t0)) || up_ms=""
	[ -n "$up_ms" ] && [ "$up_ms" -le 120000 ] && ok=1 || ok=0
	verdict COR-301 "$ok" "live: a memory rule (target 25 %, pods holding 60 MB of a 64 MiB reservation, range 1..4, cooldowns 30 s, evaluation every 15 s) reaches 4 ready pods ${up_ms:-never} ms after the deploy (want within 120000 ms = the cooldown plus two intervals plus the start); pod counts over time:$seen"
	[ -n "$four" ] || { nca_q app remove as1 >>"$LOG" 2>&1; return 0; }
	sleep 20
	for m in m1 m2 m3 m4; do
		ctns_on "$m" | awk 'index($2, "as1/") == 1 {print $1}' | while read -r cid; do mx "$m" docker exec "$cid" rm -f /dev/shm/load </dev/null; done
	done
	t0=$(mono_ms)
	seen=""
	lastn=""
	local one=""
	while [ $(($(mono_ms) - t0)) -lt 240000 ]; do
		n=$(n_pods as1 2>/dev/null)
		[ "$n" = "$lastn" ] || seen="$seen $((($(mono_ms) - t0) / 1000))s:$n"
		lastn=$n
		[ "$n" = 1 ] && { one=$(mono_ms); break; }
		sleep 3
	done
	[ -n "$one" ] && down_ms=$((one - t0)) || down_ms=""
	[ -n "$down_ms" ] && [ "$down_ms" -le 120000 ] && ok=1 || ok=0
	verdict COR-301 "$ok" "live: after the load stops (the files in /dev/shm removed) the app returns to min 1 pod ${down_ms:-never} ms later (want within 120000 ms: the scale-down cooldown 30 s plus two intervals); pod counts:$seen"
	nca_q app remove as1 >>"$LOG" 2>&1
	note COR-301 "not shown here: the in-process decision table (500 decisions, oracle, floor-versus-ceil control, custom rules, the square wave), the busy-loop CPU variant and the total-as-mean control"
	return 0
}

# ── COR317: handler runs per event, the record's live scenario ──────────────────────────────

# c317 CMD ARGS...: scripts/live/cor317.py against m1 with the init key (which stays in $WORK/auth.hdr).
c317() { python3 "$HERE/cor317.py" "$1" "https://$(ip_of m1):7400" "$WORK/auth.hdr" "${@:2}"; }
# Publish the SDK image to an identical loopback registry on each machine so the engine
# can resolve and pull the same digest, even when the handler runs on a different controller.
C317_REGISTRY=registry:2.8.3
C317_SDK_TAG=127.0.0.1:5511/cor317/sdk:1
c317_sdk_image() {
	local src tag="$LIVE_PREFIX-cor317-sdk:1"
	docker image inspect "$C317_REGISTRY" >/dev/null 2>&1 || timeout 300 docker pull "$C317_REGISTRY" >>"$LOG" 2>&1 || return 1
	src=$(docker create --pull=never "$CLIENT_IMAGE" 2>>"$LOG") || return 1
	if ! docker cp "$ROOT/sdk/python/src" "$src:/opt/nca" >>"$LOG" 2>&1 ||
		! docker commit --change 'ENV PYTHONPATH=/opt/nca PYTHONDONTWRITEBYTECODE=1' "$src" "$tag" >>"$LOG" 2>&1; then
		docker rm "$src" >>"$LOG" 2>&1
		return 1
	fi
	docker rm "$src" >>"$LOG" 2>&1 || return 1
	timeout 120 docker save -o "$C317_DIR/sdk-images.tar" "$C317_REGISTRY" "$tag" >>"$LOG" 2>&1
}
c317_publish_sdk() {
	local m=$1 digest
	if ! mx "$m" docker inspect cor317-registry >/dev/null 2>&1 </dev/null; then
		MX_TIMEOUT=120 mx "$m" docker load <"$C317_DIR/sdk-images.tar" >>"$LOG" 2>&1 || return 1
		mx "$m" docker run -d --name cor317-registry --network host \
			-e REGISTRY_HTTP_ADDR=127.0.0.1:5511 "$C317_REGISTRY" >>"$LOG" 2>&1 </dev/null || return 1
	fi
	wait_until 45 "$m COR-317 registry" mx "$m" curl -fsS -m 2 http://127.0.0.1:5511/v2/ || return 1
	mx "$m" docker tag "$LIVE_PREFIX-cor317-sdk:1" "$C317_SDK_TAG" >>"$LOG" 2>&1 </dev/null &&
		mx "$m" docker push "$C317_SDK_TAG" >>"$LOG" 2>&1 </dev/null || return 1
	digest=$(mx "$m" docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$C317_SDK_TAG" </dev/null |
		awk -v prefix="${C317_SDK_TAG%:*}@sha256:" 'index($0, prefix) == 1 { print; exit }')
	[ -n "$digest" ] && [ "${C317_SDK_IMAGE:-$digest}" = "$digest" ] || return 1
	C317_SDK_IMAGE=$digest
}
# The handler apps: infra (pod_a volume.create, pod_b volume.*, pod_c capacity.needed with port and health),
# infra2 (volume.*) and infra3 (a Python SDK pod for volume.create). Each run writes one line
# "HANDLER-<tag> <NCA_ENDPOINT> <NCA_EVENT>"; pod_c then listens on its port 8080 for 6 s with busybox httpd -vv,
# which logs every request it gets, and makes one request to itself (the control that the listener logs).
C317_HANDLERS=$(
	cat <<'PY'
import os
from nabedra_container_apps import App, Cluster, Handler, PodSpec
def h(ev, tag, more="", **kw):
    cmd = 'printf "HANDLER-' + tag + ' %s %s\\n" "$NCA_ENDPOINT" "$NCA_EVENT"' + more
    return Handler(ev, pod_spec=PodSpec("busybox:stable", cpu=0.02, memory="16Mi", command=["sh", "-c", cmd], **kw))
listen = ("; mkdir -p /www; echo ok > /www/h; httpd -f -vv -p 8080 -h /www & sleep 1; "
          "wget -q -O /dev/null http://127.0.0.1:8080/h; sleep 6; echo HANDLER-C-END")
code = """import json, os
from nabedra_container_apps import Cluster, Event
raw = os.environ["NCA_EVENT"]
e = Event.from_env()
with Cluster.from_env() as c:
    machines = sorted(m.id for m in c.machines.list())
print("HANDLER-E", os.environ["NCA_ENDPOINT"], raw)
print("SDK-E", json.dumps({"event_id": e.id, "event_type": e.type, "machines": machines}))"""
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    hp = Handler("volume.create", pod_spec=PodSpec(os.environ["C317_SDK_IMAGE"], cpu=0.05, memory="64Mi", command=["python3", "-c", code]))
    c.deploy(App("infra", handlers=[h("volume.create", "A"), h("volume.*", "B"),
                                    h("capacity.needed", "C", listen, port=8080, health="/h")]),
             App("infra2", handlers=[h("volume.*", "D")]),
             App("infra3", handlers=[hp]))
    print("handlers deployed")
PY
)
# The HTTPS webhook receiver in the client container: one JSON line per request (event id header, raw body); it
# ends when /tmp/c317/stop exists.
C317_RECEIVER=$(
	cat <<'PY'
import http.server, json, os, ssl, threading, time
L = threading.Lock()
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        with L, open("/tmp/c317/hooks.jsonl", "a") as f:
            f.write(json.dumps({"event_id": self.headers.get("X-NCA-Event-Id"), "delivery_id": self.headers.get("X-NCA-Delivery-Id"),
                                "body": body.decode("utf-8", "replace")}) + "\n")
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
    def log_message(self, *a): pass
s = http.server.ThreadingHTTPServer(("0.0.0.0", 9317), H)
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
c.load_cert_chain("/tmp/c317/pki/srv.crt", "/tmp/c317/pki/srv.key")
s.socket = c.wrap_socket(s.socket, server_side=True)
threading.Thread(target=s.serve_forever, daemon=True).start()
end = time.time() + 7200
while time.time() < end and not os.path.exists("/tmp/c317/stop"):
    time.sleep(1)
PY
)
# cluster.watch() of the SDK in the client container from the cursor C317_BASE: each Event written back as its §12.1
# JSON object (timestamp: the datetime as Unix ms); an error ends the watch with an {"error"} line.
C317_WATCH=$(
	cat <<'PY'
import datetime, json, os, threading, time
from nabedra_container_apps import Cluster
out = open("/tmp/c317/watch.jsonl", "a", buffering=1)
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
def run():
    try:
        with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
            for e in c.watch(events=["volume.*", "capacity.needed", "machine.joined"], cursor=int(os.environ["C317_BASE"])):
                out.write(json.dumps({"id": e.id, "cursor": e.cursor, "type": e.type,
                                      "timestamp": (e.timestamp - EPOCH) // datetime.timedelta(milliseconds=1),
                                      "cluster_id": e.cluster_id, "app_id": e.app_id, "machine_id": e.machine_id,
                                      "data": e.data}) + "\n")
    except Exception as x:
        out.write(json.dumps({"error": type(x).__name__ + ": " + str(x)[:300]}) + "\n")
threading.Thread(target=run, daemon=True).start()
end = time.time() + 7200
while time.time() < end and not os.path.exists("/tmp/c317/stop"):
    time.sleep(1)
os._exit(0)
PY
)
# Docker start and exit events record the actual attempts and exit codes independently of Delivery.state.
C317_REC='timeout 7200 docker events --filter type=container --filter event=start --filter event=die --filter label=nca.op=job --format "{{.Action}} {{.TimeNano}} {{.Actor.ID}} {{index .Actor.Attributes \"nca.alloc\"}} {{with index .Actor.Attributes \"exitCode\"}}{{.}}{{else}}-{{end}}" >> /tmp/c317-ctn.log 2>&1'
c317_rec_start() { docker exec -d "$(ctr "$1")" sh -c "$C317_REC" >>"$LOG" 2>&1; }
c317_rec_alive() { mx "$1" pgrep -f 'docker events --filter type=container' </dev/null >/dev/null 2>&1; }
# c317_vstate: the states of the slots of vols/data, sorted and counted ("20 available")
c317_vstate() {
	api m1 /v2/apps/vols/volumes/data/status | python3 -c '
import collections,json,sys
d = json.load(sys.stdin)
if "error" in d:
    print("none" if d["error"].get("code") == "not_found" else "unread")
else:
    c = collections.Counter(v["state"] for v in d["items"])
    print(" ".join("%d %s" % (n, s) for s, n in sorted(c.items())) or "none")' 2>/dev/null || echo unread
}
c317_answered() { grep -c " $1 .* applied=True" "$C317_DIR/answers.txt" 2>/dev/null; }

# c317_dns_sample: while a pod_c run's container runs on a controller, ask from the dq pod for infra.internal (the
# handler app's name) and, as the control, dq.internal; counted in C317_S (samples), C317_SA (samples where
# infra.internal had an address), C317_SC (control answers with an address).
C317_S=0
C317_SA=0
C317_SC=0
C317_CH=""
c317_dns_sample() {
	local m running=0 r1 r2 i
	[ -n "$C317_CH" ] || C317_CH=$(c317 cpod "$C317_BASE" 2>>"$LOG")
	[ -n "$C317_CH" ] || return 0
	for m in m1 m2 m3; do
		mx "$m" docker ps --filter label=nca.op=job --format '{{.Label "nca.alloc"}}' </dev/null 2>/dev/null | grep -q "^infra/$C317_CH\." && running=1
	done
	[ "$running" = 1 ] || return 0
	# a UDP query that got no reply packet within 2 s (EMPTY) is asked once more; a pair still without a reply is not
	# a sample (it says nothing about either name)
	for i in 1 2; do
		r1=$(pod_query "$DQC" "$DQM" infra.internal udp plain)
		r2=$(pod_query "$DQC" "$DQM" dq.internal udp plain)
		log "COR-317 DNS while a pod_c run runs (try $i): infra.internal: $r1; dq.internal: $r2"
		[ -n "$r1" ] && [ -n "$r2" ] && [ "$r1" != EMPTY ] && [ "$r2" != EMPTY ] && break
	done
	[ -n "$r1" ] && [ -n "$r2" ] && [ "$r1" != EMPTY ] && [ "$r2" != EMPTY ] || return 0
	C317_S=$((C317_S + 1))
	case $r1 in *"answers=0 "*) ;; *) C317_SA=$((C317_SA + 1)) ;; esac
	case $r2 in *"answers=0 "* | EMPTY) ;; *) C317_SC=$((C317_SC + 1)) ;; esac
}

step_cor317() {
	local ok d base end joined jts quiet_end m n t0 out rc dq_mine=0 hp i want=20 ans_pid
	local nmach=${#MACHINES[@]} C317_SDK_IMAGE=""
	d=$WORK/cor317
	C317_DIR=$d
	rm -rf "$d"
	mkdir -p "$d"
	chmod 700 "$d"
	if [ "${BLK3_ONLY:-}" = COR317 ]; then
		[ "$nmach" = 3 ] && three_controller_voters && machines_up 3 && ! docker container inspect "$(ctr m4)" >/dev/null 2>&1 ||
			{ fail COR-317 "expected exactly three controller machines and no fourth machine"; return 1; }
	fi
	# ── a test CA for the HTTPS receiver of cluster webhook w317, trusted by every machine (read at the restarts below)
	local pki=$d/pki
	mkdir -p "$pki"
	{
		openssl req -x509 -newkey rsa:2048 -nodes -keyout "$pki/ca.key" -out "$pki/ca.crt" -subj /CN=cor317-hook-ca -days 2 &&
			printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >"$pki/ext" &&
			openssl req -newkey rsa:2048 -nodes -keyout "$pki/srv.key" -out "$pki/srv.csr" -subj /CN=hook317 &&
			openssl x509 -req -in "$pki/srv.csr" -CA "$pki/ca.crt" -CAkey "$pki/ca.key" -CAcreateserial -out "$pki/srv.crt" -days 2 -extfile "$pki/ext"
	} >>"$LOG" 2>&1
	for m in "${MACHINES[@]}"; do
		docker cp "$pki/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/cor317-hook.crt" >>"$LOG" 2>&1 && mx "$m" update-ca-certificates </dev/null >>"$LOG" 2>&1 ||
			{ fail COR-317 "could not install the webhook CA on $m"; return 1; }
	done
	for m in "${MACHINES[@]}"; do mx "$m" systemctl restart nca </dev/null >>"$LOG" 2>&1 || { fail COR-317 "could not restart $m"; return 1; }; done
	wait_until 120 "$nmach machines up after the restarts" machines_up "$nmach" && wait_until 60 "a leader" leader_machine ||
		{ fail COR-317 "the cluster did not recover after the restarts"; return 1; }
	sleep 5
	docker exec "$(ctr client)" sh -c 'rm -rf /tmp/c317 && mkdir -p /tmp/c317' >>"$LOG" 2>&1
	docker cp "$pki" "$(ctr client):/tmp/c317/pki" >>"$LOG" 2>&1
	docker exec -d "$(ctr client)" python3 -c "$C317_RECEIVER" >>"$LOG" 2>&1
	# ── the handler apps, the DNS query pod
	c317_sdk_image || { fail COR-317 "could not build the Python SDK handler image"; return 1; }
	for m in m1 m2 m3; do c317_publish_sdk "$m" || { fail COR-317 "could not publish the SDK handler image on $m"; return 1; }; done
	note COR-317 "SDK handler image on all three controllers: $C317_SDK_IMAGE"
	out=$(docker exec -i -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of m1):7400" \
		-e "NCA_API_KEY=$(cat "$KEY_FILE")" -e "C317_SDK_IMAGE=$C317_SDK_IMAGE" \
		"$(ctr client)" timeout 300 python3 - <<<"$C317_HANDLERS" 2>>"$LOG")
	log "COR-317 setup: $out"
	printf '%s' "$out" | grep -q 'handlers deployed' || { fail COR-317 "the handler apps infra, infra2 and infra3 could not be deployed: $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ' | cut -c1-200)"; return 1; }
	[ -n "${DQC:-}" ] || dq_mine=1
	ensure_dq || { fail COR-317 "the DNS query pod dq is not ready"; return 1; }
	# ── cluster webhook w317 (volume.*, capacity.needed, machine.joined) to the receiver; its signing secret is a
	# random value set as secret wk317 (never printed)
	python3 -c 'import secrets; print(secrets.token_urlsafe(24), end="")' | nca_on m1 secret set wk317 --value-stdin >>"$LOG"
	printf '{"name": "w317", "url": "https://%s:9317/hook", "events": ["volume.*", "capacity.needed", "machine.joined"], "secret": {"secret": "wk317"}}' "$CLIENT_IP" >"$d/w317.json"
	api m1 /v2/webhooks/w317 -X PUT -H 'Content-Type: application/json' --data-binary @"$d/w317.json" >>"$LOG" 2>&1
	sleep 3
	out=$(api m1 /v2/webhooks/w317:test -X POST -H 'Content-Type: application/json' --data '{}')
	n=$(docker exec "$(ctr client)" sh -c 'grep -c . /tmp/c317/hooks.jsonl 2>/dev/null')
	printf '%s' "$out" | grep -q '"ok": *true' && [ "${n:-0}" -ge 1 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "precondition: POST /v2/webhooks/w317:test answers $(printf '%s' "$out" | tr -d '\n' | cut -c1-120) and the HTTPS receiver in the client container ($CLIENT_IP:9317, a test CA the $nmach machines trust) logged ${n:-0} request(s) (want ok true and 1 or more)"
	[ "$ok" = 1 ] || return 1
	sleep 2
	base=$(c317 head 2>>"$LOG")
	[ -n "$base" ] || { fail COR-317 "the event head could not be read"; return 1; }
	C317_BASE=$base
	log "COR-317 base event id $base"
	# ── the readers: cluster.watch() in the client container, container start logs on every machine, and this test's
	# volume handler (the stand-in for a cloud: it answers each volume.* event through the admin API)
	docker exec -d -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of m1):7400" -e "NCA_API_KEY=$(cat "$KEY_FILE")" -e "C317_BASE=$base" \
		"$(ctr client)" python3 -c "$C317_WATCH" >>"$LOG" 2>&1
	for m in "${MACHINES[@]}"; do
		mx "$m" sh -c 'pkill -f "[d]ocker events --filter type=container"; rm -f /tmp/c317-ctn.log' </dev/null >>"$LOG" 2>&1
		c317_rec_start "$m" && wait_until 20 "$m job start collector" c317_rec_alive "$m" ||
			{ fail COR-317 "could not start the job event collector on $m"; return 1; }
	done
	rm -f "$d/answer.stop"
	c317 answer "$base" "$d/answers.txt" "$d/answer.stop" >>"$LOG" 2>&1 &
	ans_pid=$!
	sleep 3
	# ── (3) a machine.joined no handler matches: m3 (a controller) leaves, is purged and joins again
	out=$(MX_TIMEOUT=240 mx m3 nca machine leave 2>&1 </dev/null)
	rc=$?
	log "COR-317 m3 leave: rc=$rc $out"
	gone3() { ! nca_via m1 machines | python3 "$HERE/lj.py" machine-id "$(ip_of m3):7400" >/dev/null; }
	[ "$rc" = 0 ] && wait_until 120 "m3 gone from the list" gone3 &&
		MX_TIMEOUT=300 mx m3 nca uninstall --purge >>"$LOG" 2>&1 </dev/null &&
		mx m3 nca install >>"$LOG" 2>&1 </dev/null && wait_until 60 "socket on m3" mx m3 test -S /run/nca/nca.sock ||
		{ fail COR-317 "m3 could not leave and reinstall before the unmatched event"; return 1; }
	CONTROLLERS="m1 m2"
	JOIN_PEER=m1 join_blk m3 controller && wait_until 180 "$nmach machines up" machines_up "$nmach" ||
		{ fail COR-317 "m3 did not rejoin the $nmach-machine cluster"; return 1; }
	CONTROLLERS="m1 m2 m3"
	local ids3
	ids3=$(for m in m1 m2 m3; do machine_id_of $m; done | sort | paste -sd,)
	voters3b() { [ "$(nca_q cluster status | python3 -c 'import json,sys; print(",".join(sorted(json.load(sys.stdin)["voter_ids"])))')" = "$ids3" ]; }
	wait_until 90 "three voters again" voters3b || { fail COR-317 "the voters are not the three controllers ($ids3)"; return 1; }
	c317_rec_alive m3 || { fail COR-317 "m3 collector stopped across the unmatched-event window"; return 1; }
	read -r joined jts < <(c317 first "$base" machine.joined 2>>"$LOG")
	log "COR-317 m3 joined again: machine.joined event ${joined:-none} at ${jts:-none}"
	[ -n "$joined" ] || { fail COR-317 "no machine.joined event was committed after the rejoin of m3"; return 1; }
	sleep 20
	quiet_end=$(date +%s%3N)
	hp=$(for i in infra infra2 infra3; do api m1 "/v2/apps/$i/pods" | tr -d '\n'; echo; done | python3 -c '
import json,sys
ls = [json.loads(l)["items"] for l in sys.stdin if l.strip()]
if len(ls) == 3: print(sum(1 for items in ls for p in items if p.get("kind") == "handler"))' 2>>"$LOG")
	# machines: name, id, role, address (for the checker)
	for m in "${MACHINES[@]}"; do printf '%s %s %s %s\n' "$m" "$(machine_id_of "$m")" "$(jf "$(machine_json "$m")" role)" "$(ip_of "$m")"; done >"$d/machines.txt"
	log "COR-317 machines: $(tr '\n' ';' <"$d/machines.txt")"
	# ── (1) 20 volume.create: app vols, 20 slots each with a persistent volume; with a volume handler deployed the
	# volume is an external disk (v2.md §11.5): one volume.create per slot, answered :ready by this test
	python3 "$HERE/mkapp.py" vols --scale 20 --cpu 0.02 --mem 16 --health none --cmd 'sleep 3600' --volume /data:data:persistent:64:noretain | on_m1 b3-vols.json
	nca_on m1 app deploy -f /tmp/b3-vols.json >>"$LOG" 2>&1
	c317_n() { [ "$(c317 count "$base" "$1" 2>>"$LOG")" -ge "$2" ] 2>/dev/null; }
	c317_vis() { [ "$(c317_vstate)" = "$1" ]; }
	wait_until 180 "20 volume.create" c317_n volume.create 20
	wait_until 120 "20 available volumes" c317_vis "20 available"
	log "COR-317 after create: $(c317_vstate)"
	# stop: the 20 disks are detached once idle (volume_idle_detach, 5 min); the capacity events are made meanwhile
	api m1 /v2/apps/vols:stop -X POST -H 'Content-Type: application/json' --data '{}' >>"$LOG" 2>&1
	t0=$(date +%s)
	# ── (1) 20 capacity.needed: app short (one pod of 64 CPUs, more than any machine) grows from 1 to 20 pending pods;
	# each growth of the one shortage is one event (the first after capacity_grace, 30 s)
	for i in $(seq 1 "$want"); do
		python3 "$HERE/mkapp.py" short --scale "$i" --cpu 64 --mem 16 --health none --cmd 'sleep 3600' | on_m1 b3-short.json
		nca_on m1 app deploy -f /tmp/b3-short.json >>"$LOG" 2>&1
		wait_until $([ "$i" = 1 ] && echo 90 || echo 45) "capacity.needed $i" c317_n capacity.needed "$i" || { log "COR-317: capacity.needed $i did not come"; break; }
	done
	nca_q app remove short >>"$LOG" 2>&1
	# ── (1) 20 volume.attach: after the 20 detaches (answered :detached) the app starts again; each slot's disk is
	# attached to the machine its pod is placed on. While waiting, the DNS samples of (6).
	# The idle clock is the leader's memory (daemon/src/volumes/mod.rs): a leader election starts the 5 minutes again,
	# so the wait allows several; the elections since the stop are logged.
	local tl=0 tdet
	while [ $(($(date +%s) - t0)) -lt 1200 ]; do
		[ "$(c317_vstate)" = "20 detached" ] && break
		if [ $(($(date +%s) - tl)) -ge 30 ]; then
			tl=$(date +%s)
			log "COR-317 waiting for the detaches, $((tl - t0)) s after the stop: volumes $(c317_vstate); leader $(leader_machine); pods of vols: $(api m1 /v2/apps/vols/pods | python3 -c 'import collections,json,sys; print(dict(collections.Counter("%s %s %s" % (p["status"], (p["machine_id"] or "-")[-2:], (p.get("message") or "")[:60]) for p in json.load(sys.stdin)["items"])))' 2>&1)"
		fi
		c317_dns_sample
		sleep 2
	done
	tdet=$(($(date +%s) - t0))
	log "COR-317 after stop: $(c317_vstate) after $tdet s; leader terms begun since the stop (journals of m1 m2 m3): $(for m in m1 m2 m3; do mx "$m" journalctl -u nca --no-pager --since "@$t0" </dev/null 2>/dev/null | grep -c 'became leader'; done | awk '{ s += $1 } END { print s + 0 }')"
	api m1 /v2/apps/vols:start -X POST -H 'Content-Type: application/json' --data '{}' >>"$LOG" 2>&1
	wait_until 180 "20 volume.attach" c317_n volume.attach 20
	wait_until 120 "20 available volumes again" c317_vis "20 available"
	log "COR-317 after start: $(c317_vstate)"
	end=$(c317 head 2>>"$LOG")
	log "COR-317 end event id ${end:-unread}"
	# ── the runs of every event up to $end end (deliveries of one app run one at a time, in event order)
	t0=$(date +%s)
	while [ $(($(date +%s) - t0)) -lt 1200 ]; do
		out=$(c317 progress "$base" "${end:-0}" 2>>"$LOG")
		case $out in done*) break ;; esac
		c317_dns_sample
		sleep 3
	done
	log "COR-317 runs: $out after $(($(date +%s) - t0)) s"
	sleep 5
	# ── read everything
	docker exec "$(ctr client)" sh -c 'cat /tmp/c317/hooks.jsonl 2>/dev/null' >"$d/hooks.jsonl"
	docker exec "$(ctr client)" sh -c 'cat /tmp/c317/watch.jsonl 2>/dev/null' >"$d/watch.jsonl"
	for m in "${MACHINES[@]}"; do
		c317_rec_alive "$m" && mx "$m" cat /tmp/c317-ctn.log </dev/null >"$d/ctn-$m.log" 2>>"$LOG" ||
			{ fail COR-317 "could not read a live job event collector on $m"; return 1; }
	done
	c317 check "$base" "${end:-0}" "$joined" "$quiet_end" "$d" "$nmach" >"$d/check.txt" 2>>"$LOG"
	rc=$?
	log "COR-317 check (exit $rc): $(tr '\n' ';' <"$d/check.txt")"
	[ "$rc" = 0 ] || { fail COR-317 "the checker (scripts/live/cor317.py check) failed with exit $rc (traceback in the log)"; return 1; }
	k() { awk -v k="$1" '$1 == k { $1 = ""; sub(/^ /, ""); print; exit }' "$d/check.txt"; }
	local nc na nd ncap nv nj
	nc=$(k n_create) na=$(k n_attach) nd=$(k n_detach) ncap=$(k n_capacity) nv=$(k n_volume) nj=$(k n_joined)
	# (1) the event counts
	[ "$nc" = "$want" ] && [ "$na" = "$want" ] && [ "$ncap" = "$want" ] && ok=1 || ok=0
	verdict COR-317 "$ok" "events committed after the handlers were deployed (ids $base..$end, from the event list): volume.create ${nc:-none}, volume.attach ${na:-none}, capacity.needed ${ncap:-none} (want exactly $want each); also volume.detach ${nd:-none}, machine.joined ${nj:-none}; the test's volume answers applied: create $(c317_answered volume.create), detach $(c317_answered volume.detach), attach $(c317_answered volume.attach); the stopped app's disks were all detached ${tdet:-?} s after the stop (volume_idle_detach is 5 min from the leader's first sight of the idle disk)"
	# (2) one run per event id of the right handler
	[ "$(k wrong_create)" = 0 ] && [ "$(k runs_A)" = "$nc" ] && [ "${nc:-0}" -ge 1 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "volume.create: per event id exactly one run of infra's pod_a (volume.create) and none of pod_b (volume.*), each after one attempt: $nc events, $(k wrong_create) with a wrong count (want 0); runs of pod_a in total $(k runs_A) (want $nc)"
	[ "$(k wrong_attach)" = 0 ] && [ "$(k wrong_detach)" = 0 ] && [ "$(k runs_B)" = "$((${nv:-0} - ${nc:-0}))" ] && [ "${na:-0}" -ge 1 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "volume.attach: per event id exactly one run of pod_b: $na events, $(k wrong_attach) with a wrong count (want 0); the $nd volume.detach events likewise: $(k wrong_detach) wrong; runs of pod_b in total $(k runs_B) (want $((${nv:-0} - ${nc:-0})): every volume event that is not a volume.create)"
	[ "$(k wrong_capacity)" = 0 ] && [ "$(k runs_C)" = "$ncap" ] && [ "${ncap:-0}" -ge 1 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "capacity.needed: per event id exactly one run of pod_c: $ncap events, $(k wrong_capacity) with a wrong count (want 0); runs of pod_c in total $(k runs_C) (want $ncap)"
	[ "$(k vol_events_with_one_D)" = "$nv" ] && [ "$(k runs_D)" = "$nv" ] && [ "${nv:-0}" -ge 1 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "the second app infra2 (volume.*): $(k vol_events_with_one_D) of $nv volume events have exactly one run of it (want all), $(k runs_D) runs in total (want $nv)"
	[ "$(k wrong_total)" = 0 ] && [ "$(k runs_untagged)" = 0 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "all $(k n_events) events in the window and all $(k runs) runs of infra, infra2 and infra3: $(k wrong_total) events with a wrong run count (want 0; ids: $(k wrong_ids)), $(k runs_untagged) runs without a HANDLER line in their log (want 0)"
	# (3) the machine.joined of m3's return
	[ "$nj" = 1 ] && [ "$(k joined_type)" = machine.joined ] && [ "$(k joined_runs)" = 0 ] && [ "$(k joined_ctns)" = 0 ] && [ "${hp:-x}" = 0 ] && [ "$(k joined_window_ms)" -ge 15000 ] 2>/dev/null && ok=1 || ok=0
	verdict COR-317 "$ok" "machine.joined (event $joined, m3 rejoined as a controller while the handlers were deployed; no handler matches it): $(k joined_runs) runs of any handler app for it (want 0), $(k joined_ctns) run containers started on any machine in the $(k joined_window_ms) ms from its commit to the next step (want 0), ${hp:-unread} handler pods listed by apps.pods of infra, infra2, infra3 at the end of that window (want 0)"
	# (4) NCA_EVENT = webhook body = cluster.watch() event, per event id
	local t c e df expected
	for t in create:volume.create attach:volume.attach detach:volume.detach capacity:capacity.needed; do
		read -r c e df <<<"$(k "cmp_${t%%:*}")"
		expected=$(k "n_${t%%:*}")
		[ "${c:-0}" = "$expected" ] && [ "$df" = 0 ] && [ "$e" = "$c" ] && [ "$(k watch_errors)" = 0 ] && ok=1 || ok=0
		verdict COR-317 "$ok" "${t#*:}: NCA_EVENT from every run, the HTTPS webhook body and the event from the SDK's cluster.watch() for the same id: ${c:-0} JSON objects compared, ${e:-0} equal, ${df:-none} different ($expected events); webhook requests $(k hook_requests), watch events $(k watch_events), watch errors $(k watch_errors)"
	done
	[ "$(k body_mismatches)" = 0 ] || fail COR-317 "$(k body_mismatches) matched events have a missing or different body"
	# (5) the machine of every run
	[ "$(k machine_unknown)" = 0 ] && [ "$(k on_worker)" = 0 ] && [ "$(k on_controller)" = "$(k runs)" ] &&
		[ "$(k endpoint_mismatch)" = 0 ] && [ "$(k with_endpoint)" = "$(k runs)" ] && [ "$(k ctn_starts)" = "$(k runs)" ] &&
		[ "$(k runs)" -ge 1 ] 2>/dev/null && ok=1 || ok=0
	verdict COR-317 "$ok" "every run has exactly one Docker container start on a controller: $(k runs) deliveries, $(k ctn_starts) starts, $(k machines), $(k on_worker) on workers, $(k machine_unknown) without exactly one start; NCA_ENDPOINT names that machine in $(( $(k with_endpoint) - $(k endpoint_mismatch) )) runs"
	# (6) the handler with port and health
	[ "$(k c_runs)" -ge "$want" ] 2>/dev/null && [ "$(k c_delivered)" = "$(k c_runs)" ] && [ "$(k c_with_self_request)" = "$(k c_runs)" ] && [ "$(k c_other_requests)" = 0 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "pod_c's PodSpec sets port 8080 and health /h; it listens on 8080 for 6 s per run (busybox httpd -vv logs each request) and makes one request to itself: $(k c_runs) runs, $(k c_delivered) delivered, $(k c_with_self_request) logged their own request (the listener's control, want all), $(k c_other_requests) requests from anywhere else, health probes included (want 0; probes of a v2 pod come every 2 s)"
	[ "$C317_S" -ge 3 ] && [ "$C317_SA" = 0 ] && [ "$C317_SC" = "$C317_S" ] && ok=1 || ok=0
	verdict COR-317 "$ok" "no DNS name resolves to the handler pods: $C317_S queries for infra.internal from the dq pod, each made while a pod_c run's container was running, $C317_SA had an address (want 3 or more queries and 0 with an address); the control dq.internal answered with an address $C317_SC times (want $C317_S)"
	# (7) Delivery.state
	[ "$(k delivered)" = "$(k runs)" ] && [ "$(k zero_exit)" = "$(k runs)" ] && [ "$(k runs)" -ge 1 ] 2>/dev/null && ok=1 || ok=0
	verdict COR-317 "$ok" "Delivery.state read after the run completed: $(k states); $(k zero_exit) independent Docker exits with code 0 (want all $(k runs) for both)"
	# (8) pattern-first negative control runs in a separate in-process build.
	[ "$(k e_runs)" = "$nc" ] && [ "$(k e_listed_all)" = "$nc" ] && [ "${nc:-0}" -ge 1 ] && ok=1 || ok=0
	verdict COR-317 "$ok" "the Python SDK handler used Event.from_env() and Cluster.from_env() on $nc volume.create events: $(k e_runs) runs and $(k e_listed_all) with the correct event type/id and the exact list of $nmach machine ids"
	note COR-317 "the external disk fixture returns synthetic device ids; it exercises committed volume events and handler runs. A handler-only app has no declared route (§7.1), and the DNS and HTTP listener checks measure whether any handler addresses or probes are published. Retained per-run evidence: $d/runs.tsv"
	# ── clean up: the handler apps first (so the removal's volume events start no run), then wait for vols' disks
	for i in infra infra2 infra3; do nca_q app remove "$i" >>"$LOG" 2>&1; done
	nca_q app remove vols >>"$LOG" 2>&1
	c317_gone() { [ "$(c317_vstate)" = none ]; }
	wait_until 480 "the volumes of vols deleted" c317_gone || fail COR-317 "clean-up: the volumes of the removed app vols are still listed ($(c317_vstate)) 480 s after its removal"
	touch "$d/answer.stop"
	wait "$ans_pid" 2>/dev/null
	log "COR-317 answers: $(cut -d' ' -f2,4 "$d/answers.txt" | sort | uniq -c | tr '\n' ';')"
	api m1 /v2/webhooks/w317 -X DELETE >>"$LOG" 2>&1
	nca_q secret remove wk317 >>"$LOG" 2>&1
	docker exec "$(ctr client)" touch /tmp/c317/stop >>"$LOG" 2>&1
	for m in "${MACHINES[@]}"; do mx "$m" pkill -f 'docker events --filter type=container' </dev/null >>"$LOG" 2>&1; done
	for m in m1 m2 m3; do mx "$m" docker rm -f cor317-registry </dev/null >>"$LOG" 2>&1; done
	if [ "$dq_mine" = 1 ]; then nca_q app remove dq >>"$LOG" 2>&1; DQC=""; DQM=""; fi
	rm -rf "$pki"
	rm -f "$d/sdk-images.tar"
	return 0
}

main() {
	local t_start
	t_start=$(date +%s)
	if [ "$MODE" = --attach ]; then
		[ -s "$KEY_FILE" ] || { echo "no $KEY_FILE: --attach needs the work directory of the run that started the machines" >&2; exit 2; }
	elif [ "${BLK3_ONLY:-}" = SEC202 ] || [ "${BLK3_ONLY:-}" = COR317 ]; then
		local record=SEC-202
		[ "$BLK3_ONLY" = COR317 ] && record=COR-317
		setup_three_controller_machines "$record" || { fail SETUP "the three $record controllers could not be started and enrolled"; echo "DONE $BLK_FAIL failed"; return 1; }
	else
		setup_machines || { fail SETUP "the machines could not be started and enrolled"; echo "DONE $BLK_FAIL failed"; return 1; }
	fi
	setup_context || { fail SETUP "the host context could not be created"; echo "DONE $BLK_FAIL failed"; return 1; }
	blk JOINS step_joins
	blk DNS60 step_dns60
	blk DNSREADY step_dnsready
	blk COR125 step_cor125
	blk PROXYDOWN step_proxydown
	blk FT202 step_ft202_start
	blk COR212X step_cor212x
	blk COR212C step_cor212c
	blk COR212N step_cor212n
	blk COR215 step_cor215
	blk SEC202 step_sec202
	blk COR301 step_cor301
	blk COR317 step_cor317
	blk FT202WAIT step_ft202_wait
	blk SEC204 step_sec204
	blk FT201 step_ft201
	blk LEADERDEP step_leaderdep
	blk EDGE302 step_edge302
	blk LEAVEWRITE step_leavewrite
	blk FT304 step_ft304
	echo "DONE $BLK_FAIL failed, $((($(date +%s) - t_start) / 60)) min, log $LOG"
	return "$BLK_FAIL"
}
main
