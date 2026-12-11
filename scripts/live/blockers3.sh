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
#   scripts/live/blockers3.sh            start four machines, enrol them (m1 init, m2 and m4 controllers, m3 worker)
#                                        and run every step
#   scripts/live/blockers3.sh --attach   run on the machines of an earlier LIVE_KEEP=1 run (WORK must be that run's
#                                        work directory: blockers2.sh uses target/live/blockers2, so
#                                        `WORK=$PWD/target/live/blockers2 LIVE_PREFIX=... --attach`)
#   BLK3_ONLY="DNS60 EDGE302" scripts/live/blockers3.sh --attach
#
# Steps (the destructive one last):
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
CONTROLLERS="m1 m2 m4"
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
	FLOW_BODY=1 FLOW_PERIOD=0.1 python3 "$HERE/request_stream.py" "$WORK/$1.flow" "$3" "$2" 3 >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/$1.pid"
	disown $!
}
stream_stop() {
	touch "$WORK/$1.flow.stop"
	if [ -f "$WORK/$1.pid" ]; then for _ in $(seq 1 100); do kill -0 "$(cat "$WORK/$1.pid")" 2>/dev/null || break; sleep 0.2; done; fi
	rm -f "$WORK/$1.flow.stop" "$WORK/$1.pid"
}

# ── setup ───────────────────────────────────────────────────────────────────────────────────

join_blk() { # M ROLE [FLAGS]
	local m=$1 role=$2 out join
	shift 2
	out=$(nca_on m1 machine invite --role "$role") || return 1
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" "$@" >>"$LOG"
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
	(umask 077 && MX_TIMEOUT=180 nca_on m1 init --name b3 --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE") || return 1
	join_blk m2 controller --ingress || return 1
	join_blk m3 worker || return 1
	join_blk m4 controller || return 1
	wait_until 180 "4 machines active" machines_up 4 || return 1
	voters3() { [ "$(nca_q cluster status | python3 "$HERE/lj.py" len voter_ids)" = 3 ]; }
	wait_until 120 "three voters" voters3 || return 1
}
setup_context() {
	mkdir -p "$CTX_HOME"
	HOME=$CTX_HOME "$NCA_BIN" context add b3 --endpoint "$(ip_of m1):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1 || return 1
	hnca machines >/dev/null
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
	mkdeploy d60 420 --image alpine:3.20 --scale 60 --cpu 0.01 --mem 16 --health / --cmd "$a60" || { fail DNS60 "deploy of d60 (60 pods) failed or did not become ready in 420 s"; return 1; }
	wait_until 180 "d60 has 60 ready pods" app_ready d60 60
	n=$(($(now_ms) - t0))
	[ "$(nca_q app status d60 | python3 "$HERE/lj.py" get ready_pods)" = 60 ] && ok=1 || ok=0
	verdict DNS60 "$ok" "d60 has 60 ready pods $n ms after the deploy started (spread: $(nca_q app pods d60 | python3 -c 'import json,sys,collections; c=collections.Counter(p["machine_id"][-2:] for p in json.load(sys.stdin)["items"]); print(dict(c))'))"
	[ "$ok" = 1 ] || return 1
	want=$(pod_addrs d60)
	[ "$(printf '%s\n' "$want" | grep -c .)" = 60 ] && ok=1 || ok=0
	verdict DNS60 "$ok" "apps.pods lists 60 distinct ready addresses"
	read -r m cid < <(ctn_ids d60 | head -n 1)
	[ -n "${cid:-}" ] || { fail DNS60 "no container of d60 found"; return 1; }
	# getent from inside a pod (musl's resolver retries over TCP on truncation)
	got=$(mx "$m" docker exec "$cid" sh -c 'getent hosts d60.internal | awk "{print \$1}" | sort -u' </dev/null)
	c=$(printf '%s\n' "$got" | grep -c .)
	[ "$c" = 60 ] && [ "$(printf '%s\n' "$got" | sort)" = "$(printf '%s\n' "$want" | sort)" ] && ok=1 || ok=0
	verdict DNS60 "$ok" "getent hosts d60.internal inside a pod (nameserver $(pod_ns "$cid" "$m")) returns $c distinct addresses (want 60), equal to the ready pods' addresses: $([ "$ok" = 1 ] && echo yes || echo no)"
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
	mkdeploy dr 200 --image alpine:3.20 --scale 3 --cpu 0.05 --mem 48 --health /cgi-bin/h --cmd "$(probe_cmd)" || { fail COR-209 "deploy of dr failed"; return 1; }
	wait_until 120 "dr ready x3" app_ready dr 3 || { fail COR-209 "dr has not 3 ready pods"; return 1; }
	sleep 3
	local lines
	lines=$(ctn_ids dr)
	read -r ma ca < <(printf '%s\n' "$lines" | sed -n 1p)
	read -r mb cb < <(printf '%s\n' "$lines" | sed -n 2p)
	want=$(pod_addrs dr)
	got=$(mx "$ma" docker exec "$ca" sh -c 'getent hosts dr.internal | awk "{print \$1}" | sort -u' </dev/null)
	[ "$(printf '%s\n' "$got" | grep -c .)" = 3 ] && [ "$got" = "$want" ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) getent hosts dr.internal inside a dr pod returns exactly the 3 ready pod addresses: $(printf '%s' "$got" | tr '\n' ' ')"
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
		got=$(mx "$ma" docker exec "$ca" sh -c 'getent hosts dr.internal | awk "{print \$1}" | sort -u' </dev/null)
		if ! printf '%s\n' "$got" | grep -qx "$bad_ip"; then t_gone=$(mono_ms); break; fi
		sleep 0.1
	done
	el=$((t_gone - t_false))
	[ -n "$t_gone" ] && [ "$el" -le 5000 ] && ok=1 || ok=0
	verdict COR-209 "$ok" "(4) measured from the reading ready: false (decision 66), $bad_ip is out of dr.internal after ${el:-never} ms (limit 5000 ms; the reading and the lookup each cost about 0.3 s); answers now: $(printf '%s' "$got" | tr '\n' ' ')"
	got=$(mx "$ma" docker exec "$ca" sh -c 'getent hosts dr.internal | awk "{print \$1}" | sort -u | wc -l' </dev/null)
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
		got=$(mx "$ma" docker exec "$ca" sh -c 'getent hosts dr.internal | awk "{print \$1}" | sort -u' </dev/null)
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
	wait_until 60 "$m up" machines_up 4
	return 0
}

# ── LEADERDEP: decision 56 ──────────────────────────────────────────────────────────────────

step_leaderdep() {
	local ok l t_kill t_ready el other id bad pods via
	l=$(leader_machine) || { fail LEADER-DEPLOY "no leader found"; return 1; }
	id=$(machine_id_of "$l")
	for via in m1 m2 m4; do [ "$via" != "$l" ] && { other=$via; break; }; done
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
	local ok m=m3 id t0 ms out rc cid before after k pend
	id=$(machine_id_of $m)
	app_json ev 4 "cd /data; if [ ! -f data.sha ]; then head -c 4194304 /dev/urandom > data.bin; sync; sha256sum data.bin > data.sha; sync; fi; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www" --volume /data:vdata:persistent:64 || { fail EDGE-302 "deploy of ev failed"; return 1; }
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
	out=$(nca_on m1 machine drain "$id" --timeout 2m 2>&1 </dev/null)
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
	for other in m1 m2 m4; do [ "$other" != "$l" ] && break; done
	gone() { ! nca_via "$other" machines | python3 "$HERE/lj.py" machine-id "$lip:7400" >/dev/null; }
	wait_until 120 "$l gone from the list" gone && ok=1 || ok=0
	verdict COR-018 "$ok" "$l ($lid) is absent from the machine list on $other after its leave"
	MX_TIMEOUT=300 mx "$l" nca uninstall --purge >>"$LOG" 2>&1 </dev/null
	mx "$l" nca install >>"$LOG" 2>&1 </dev/null
	wait_until 60 "socket on $l" mx "$l" test -S /run/nca/nca.sock
	CONTROLLERS="$other"
	join_blk "$l" controller && wait_until 180 "4 machines up" machines_up 4
	CONTROLLERS="m1 m2 m4"
	nca_q secret remove leave-w >>"$LOG" 2>&1
	return 0
}

main() {
	local t_start
	t_start=$(date +%s)
	if [ "$MODE" = --attach ]; then
		[ -s "$KEY_FILE" ] || { echo "no $KEY_FILE: --attach needs the work directory of the run that started the machines" >&2; exit 2; }
	else
		setup_machines || { fail SETUP "the machines could not be started and enrolled"; echo "DONE $BLK_FAIL failed"; return 1; }
	fi
	setup_context || { fail SETUP "the host context could not be created"; echo "DONE $BLK_FAIL failed"; return 1; }
	blk DNS60 step_dns60
	blk DNSREADY step_dnsready
	blk COR125 step_cor125
	blk PROXYDOWN step_proxydown
	blk LEADERDEP step_leaderdep
	blk EDGE302 step_edge302
	blk LEAVEWRITE step_leavewrite
	echo "DONE $BLK_FAIL failed, $((($(date +%s) - t_start) / 60)) min, log $LOG"
	return "$BLK_FAIL"
}
main
