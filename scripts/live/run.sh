#!/usr/bin/env bash
# The live check (plans/1.0.0.md, Tests, "Live check"; 1.1.0 commands, admin API v2): three
# privileged Debian containers on the local Docker, each with systemd, its own Docker Engine and
# `nca daemon`, on a user-defined network with fixed addresses. One pass, one line per step:
#
#   STEP <n> <name>: PASS|FAIL <detail>
#
# Exit status is the number of failed steps (0: all passed). A step whose prerequisite failed is
# reported FAIL without running; independent steps still run. Diagnostics: target/live/live.log.
#
#   scripts/live/run.sh                 build nca (unless NCA_BIN is set) and run steps 1-11 and P4
#   scripts/live/run.sh --provision     build, start and enroll the three machines only
#   scripts/live/run.sh --sdk-provision isolate the SDK review cluster and run its live tests
#   scripts/live/run.sh --preflight     only the machines: inner Docker runs busybox, WireGuard
#                                       between machines, nft inet family, br_netfilter; tear down
#
# The machines: m1 runs `nca init` (controller, ingress), m2 joins as a controller with
# --ingress, m3 joins as a worker. Pods are checked through the admin API (`nca app status`,
# `nca app pods`) and the ingress routes, never through container labels. The API key printed by
# `nca init` is kept in $WORK/api_key (0600), never in the log; the host-side CLI uses it through
# a context under $WORK/home.
#
# Environment: NCA_BIN (prebuilt binary), LIVE_KEEP=1 (leave the machines up), CADDY_IMAGE,
# LIVE_SUBNET_PREFIX (default 172.31.250), LIVE_CPUS (2), LIVE_MEMORY (3g), SDK_PYTHON,
# SDK_LIVE_TESTS (unittest arguments of the SDK live step, run in the client container from the SDK
# directory; default `discover -v -s tests/live -t .`).
# Quiet machine: each machine gets --cpus and --memory; images are built and loaded one at a time.
# Step functions and helpers are called through run_step and wait_until.
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
WORK=$ROOT/target/live
if [ "$MODE" = --sdk-provision ]; then
	WORK=$WORK/sdk-review
	LIVE_PREFIX=${LIVE_PREFIX:-nca-sdk-review}
	LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252}
fi
LOG=$WORK/live.log
mkdir -p "$WORK"
# --attach keeps the log and the machines of an earlier LIVE_KEEP=1 run (see LIVE_ONLY below).
if [ "$MODE" = --attach ]; then
	LIVE_ATTACH=1
	NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
else
	: >"$LOG"
fi
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"

SLOT=${TLC_SLOT:-$HOME/nca/bin/tlc-slot}
KEY_FILE=$WORK/api_key
CTX_HOME=$WORK/home

cleanup() {
	jobs -p | xargs -r kill 2>/dev/null
	if [ "$MODE" = --attach ] || { [ "$MODE" != --sdk-provision ] && [ "${LIVE_KEEP:-0}" = 1 ]; }; then
		log "LIVE_KEEP=1: machines left running"
	else
		teardown
	fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ── setup (reported as step 0; every later step needs it) ──────────────────────────────────

build_nca() {
	if [ -n "${NCA_BIN:-}" ]; then
		[ -x "$NCA_BIN" ] || return 1
		return 0
	fi
	local slot=()
	[ -x "$SLOT" ] && slot=("$SLOT")
	log "building nca (release)"
	(cd "$ROOT/daemon" && timeout 3600 "${slot[@]}" cargo build --release -j 4) >>"$LOG" 2>&1 || return 1
	NCA_BIN=$ROOT/daemon/target/release/nca
}

step_setup() {
	teardown
	rm -rf "$CTX_HOME" "$KEY_FILE"
	if [ "$MODE" != --preflight ]; then
		build_nca || { DETAIL="cargo build --release failed"; return 1; }
	fi
	build_machine_image || { DETAIL="docker build of Dockerfile.machine failed"; return 1; }
	pull_and_save_images || { DETAIL="pulling ${LIVE_IMAGES[*]} failed"; return 1; }
	start_machines || { DETAIL="docker run of the machines failed"; return 1; }
	prepare_machines || { DETAIL="inner Docker did not come up or image load failed"; return 1; }
	if [ "$MODE" != --preflight ]; then
		start_client || { DETAIL="client container ($CLIENT_IMAGE) did not start"; return 1; }
	fi
	DETAIL="${#MACHINES[@]} machines on $LIVE_SUBNET_PREFIX.0/24, inner Docker up, ${#LIVE_IMAGES[@]} images loaded"
}

# ── preflight: what the daemon will need from each machine ───────────────────────────────────

preflight_machine() {
	local m=$1
	mx "$m" docker run --rm busybox:stable echo inner-ok | grep -q inner-ok || { DETAIL="$m: busybox"; return 1; }
	mx "$m" test -e /proc/sys/net/bridge/bridge-nf-call-iptables || { DETAIL="$m: br_netfilter"; return 1; }
	mx "$m" nft -f - <<'EOF' || { DETAIL="$m: nft inet"; return 1; }
table inet nca_preflight {
	chain forward {
		type filter hook forward priority 0; policy accept;
		ip saddr 100.64.0.0/10 ip daddr 100.64.0.0/10 ct state established,related accept
	}
	chain postrouting {
		type nat hook postrouting priority 100; policy accept;
		ip saddr 100.64.0.0/10 ip daddr != 100.64.0.0/10 masquerade
	}
}
EOF
	mx "$m" nft delete table inet nca_preflight || { DETAIL="$m: nft delete"; return 1; }
}

wireguard_up() { # MACHINE OVERLAY_ADDR
	mx "$1" sh -ec '
		umask 077
		key=$(mktemp /run/nca-wg-preflight.XXXXXX)
		trap '\''rm -f -- "$key"'\'' EXIT
		wg genkey > "$key"
		ip link add wgpre type wireguard
		wg set wgpre private-key "$key" listen-port 51820
		ip addr add "$1/24" dev wgpre
		ip link set wgpre up
		wg show wgpre public-key
	' sh "$2"
}

step_preflight() {
	local m key1 key2
	for m in "${MACHINES[@]}"; do preflight_machine "$m" || return 1; done
	key1=$(wireguard_up m1 10.99.0.1) && key2=$(wireguard_up m2 10.99.0.2) ||
		{ DETAIL="WireGuard devices"; return 1; }
	mx m1 wg set wgpre peer "$key2" allowed-ips 10.99.0.2/32 endpoint "$(ip_of m2):51820" &&
		mx m2 wg set wgpre peer "$key1" allowed-ips 10.99.0.1/32 endpoint "$(ip_of m1):51820" ||
		{ DETAIL="WireGuard peer configuration"; return 1; }
	mx m1 docker run --rm --network host busybox:stable ping -c 2 -W 2 10.99.0.2 >>"$LOG" 2>&1 ||
		{ DETAIL="no ping m1 -> m2 over WireGuard"; return 1; }
	mx m1 ip link del wgpre && mx m2 ip link del wgpre || { DETAIL="WireGuard teardown"; return 1; }
	DETAIL="busybox on 3 inner engines; br_netfilter; nft inet filter+nat; WireGuard m1->m2 ping"
}

# ── specs (v2.md section 7: exactly the SDK's to_dict() JSON) ─────────────────────────────────

MIB=1048576

# web_app SCALE VER: busybox httpd on 8080 answering "web-<VER>-<hostname>", routed as
# web.live.test. A new VER changes the pod environment, so it is a rolling update.
web_app() {
	cat <<EOF
{
  "id": "web",
  "pod_spec": {
    "image": "busybox:stable", "port": 8080, "cpu": 0.1, "memory": $((64 * MIB)),
    "env": {"VER": "$2"},
    "command": ["sh", "-c", "mkdir -p /www && echo web-\$VER-\$(cat /proc/sys/kernel/random/uuid | cut -c1-8) > /www/index.html && echo out-\$VER && echo err-\$VER >&2 && exec httpd -f -p 8080 -h /www"],
    "health": "/"
  },
  "scale": $1,
  "routes": [{"domain": "web.live.test", "path": "/", "https": false}],
  "volumes": {},
  "labels": {"live": "true"},
  "handlers": []
}
EOF
}

# site_app IMAGE: nginx on port 80 routed as site.live.test (scale 2); a new IMAGE is a rolling update.
site_app() {
	cat <<EOF
{
  "id": "site",
  "pod_spec": {
    "image": "$1", "port": 80, "cpu": 0.1, "memory": $((64 * MIB)),
    "env": {}, "command": null, "health": "/"
  },
  "scale": ${2:-2},
  "routes": [{"domain": "site.live.test", "path": "/", "https": false}],
  "volumes": {},
  "labels": {"live": "true"},
  "handlers": []
}
EOF
}

# client_app: serves the SHA-256 of its secret at /secret and, at /peer, what it last fetched
# from http://web.internal:8080/ ("refused" while no Connection allows client -> web).
client_app() {
	cat <<EOF
{
  "id": "client",
  "pod_spec": {
    "image": "busybox:stable", "port": 8080, "cpu": 0.1, "memory": $((64 * MIB)),
    "env": {"LIVE_SECRET": {"secret": "live-secret"}},
    "command": ["sh", "-c", "mkdir -p /www && echo \"\$LIVE_SECRET\" | sha256sum | cut -c1-64 > /www/secret && echo refused > /www/peer && httpd -p 8080 -h /www && while true; do if wget -q -T 3 -O /www/peer.tmp http://web.internal:8080/; then mv /www/peer.tmp /www/peer; else echo refused > /www/peer; fi; sleep 2; done"],
    "health": "/secret"
  },
  "scale": 1,
  "routes": [{"domain": "client.live.test", "path": "/", "https": false}],
  "volumes": {},
  "labels": {"live": "true"},
  "handlers": []
}
EOF
}

tock_cron() {
	cat <<EOF
{
  "cron_id": "tock",
  "pod_spec": {"image": "busybox:stable", "cpu": 0.1, "memory": $((64 * MIB)), "command": ["sh", "-c", "echo tock-ran"]},
  "schedule": null, "timezone": "UTC", "app_id": null, "retries": 0, "timeout": 120000, "labels": {}
}
EOF
}

# nca_q ARGS...: the CLI on a controller that answers (m1 first), for helpers that must survive a
# stopped m1.
nca_q() {
	local m
	for m in m1 m2 m4; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
# member_controller [EXCLUDE]: a running controller (m1 m2 m4) that is a member and answers.
member_controller() {
	local m
	[ -z "${PEER_ONLY:-}" ] || { printf '%s' "$PEER_ONLY"; return 0; }
	for m in m1 m2 m4; do
		[ "$m" != "${1:-}" ] && machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1 && { printf '%s' "$m"; return 0; }
	done
	return 1
}

# on_m1 FILE_NAME: copies stdin to /tmp/FILE_NAME on m1 (for `-f`).
on_m1() { mx m1 sh -c "cat > /tmp/$1"; }

# deploy_web SCALE VER: `nca app deploy -f` on m1, waiting until the deployment is ready.
deploy_web() {
	web_app "$1" "$2" | on_m1 live-web.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-web.json --wait 300s | tee "$WORK/last-deploy.json" >>"$LOG"
}
# deploy_nowait FILE_NAME: `app deploy -f /tmp/FILE_NAME` without --wait; the answer is kept in
# $WORK/last-deploy.json (a Deployment: .action, .revision, .changes).
deploy_nowait() { nca_on m1 app deploy -f "/tmp/$1" | tee "$WORK/last-deploy.json" >>"$LOG"; }
last_deploy() { python3 "$HERE/lj.py" path "$1" <"$WORK/last-deploy.json"; } # KEY or deployment.KEY
cluster_revision() { nca_on m1 cluster status | python3 "$HERE/lj.py" get revision; }
app_generation() { nca_on m1 app status "$1" | python3 "$HERE/lj.py" get generation; }
history_count() { nca_on m1 app history "$1" | python3 "$HERE/lj.py" count; }

# flow_start HOST...: curl each HOST through the ingress of m1 and m2 about 15 times a second in
# the background; every answer is one line "ms ip http_code seconds curl-exit-N host" in
# $WORK/flow.log (000: no answer). The time is when the answer ended.
flow_start() {
	local ips=${FLOW_IPS:-"$(ip_of m1) $(ip_of m2)"} hosts="$*"
	flow_stop
	: >"$WORK/flow.log"
	(
		while :; do
			for h in $hosts; do
				for ip in $ips; do
					out=$(curl -s -o /dev/null -m "${FLOW_TIMEOUT:-3}" -w '%{http_code} %{time_total} curl-exit-%{exitcode}' -H "Host: $h" "http://$ip/" 2>/dev/null)
					printf '%s %s %s %s\n' "$(now_ms)" "$ip" "$out" "$h"
				done
			done
			sleep 0.05
		done
	) >>"$WORK/flow.log" 2>/dev/null &
	echo $! >"$WORK/flow.pid"
	disown $!
}
flow_stop() {
	if [ -f "$WORK/flow.pid" ]; then kill "$(cat "$WORK/flow.pid")" 2>/dev/null || true; fi
	rm -f "$WORK/flow.pid"
	sleep 1
}
flow_total() { wc -l <"$WORK/flow.log"; }
flow_failed() { awk '$3 != 200' "$WORK/flow.log" | wc -l; }
flow_slow() { awk -v s="${1:-1}" '$3 == 200 && $4 > s' "$WORK/flow.log" | wc -l; } # answered, but slower than S seconds
flow_maxlat() { awk 'BEGIN{m=0} $3 == 200 && $4 > m {m=$4} END{print m}' "$WORK/flow.log"; }
# flow_summary: "F failed, S slower than 1 s, slowest X s, of N" and the failing lines in the log.
flow_summary() {
	awk '$3 != 200 {print "FLOW-FAIL " $0}' "$WORK/flow.log" >>"$LOG"
	awk '$3 == 200 && $4 > 1 {print "FLOW-SLOW " $0}' "$WORK/flow.log" >>"$LOG"
	printf '%s failed, %s slower than 1 s, slowest %s s, of %s' "$(flow_failed)" "$(flow_slow 1)" "$(flow_maxlat)" "$(flow_total)"
	awk '$3 != 200 {c[$6]++} END {for (h in c) printf " [%s: %d failed]", h, c[h]}' "$WORK/flow.log"
	awk '$3 == 200 && $4 > 1 {c[$6]++} END {for (h in c) printf " [%s: %d slow]", h, c[h]}' "$WORK/flow.log"
}

app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
app_stopped() { nca_q app status "$1" | python3 "$HERE/lj.py" app-stopped; }
machines_ready() { nca_q machines | python3 "$HERE/lj.py" machines-ready "$1"; }

# fetch HOST IP [PATH]: GET through the ingress on IP with that Host header.
fetch() { curl -fsS -m 5 -H "Host: $1" "http://$2${3:-/}" 2>>"$LOG"; }
route_has() { fetch "$1" "$2" "${4:-/}" | grep -q -- "$3"; } # HOST IP NEEDLE [PATH]
route_down() { ! fetch "$1" "$2" >/dev/null; }

# hnca ARGS...: the CLI on the host, through the context "live" (TLS, API key).
hnca() { HOME=$CTX_HOME timeout 120 "$NCA_BIN" --context live --json "$@" 2>>"$LOG"; }

# start_events: `nca events --follow` from the host through the context, kept in the background
# (its own session, so it survives --attach runs) and written to $WORK/events.ndjson.
start_events() {
	stop_events
	: >"$WORK/events.ndjson"
	HOME=$CTX_HOME setsid nohup "$NCA_BIN" --context live --json events --follow \
		>"$WORK/events.ndjson" 2>"$WORK/events.err" </dev/null &
	echo $! >"$WORK/events.pid"
	disown $! # not a job of this shell: cleanup must not kill it
	# a second follower through m2 (context live2), so one of them has an endpoint that stays up
	HOME=$CTX_HOME "$NCA_BIN" context add live2 --endpoint "$(ip_of m2):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1
	: >"$WORK/events2.ndjson"
	HOME=$CTX_HOME setsid nohup "$NCA_BIN" --context live2 --json events --follow \
		>"$WORK/events2.ndjson" 2>"$WORK/events2.err" </dev/null &
	echo $! >"$WORK/events2.pid"
	disown $!
}
event_count() { grep -c "\"type\": *\"$1\"" "$WORK/events.ndjson" 2>/dev/null; } # TYPE (exact)
event_seen() { grep -q "\"type\": *\"$1\"" "$WORK/events.ndjson" 2>/dev/null; }

# sdk_py CODE [ENDPOINT_MACHINE]: Python 3.11 + the SDK source in the client container, the cluster
# endpoint (default m1) and the init key in the environment, stdout returned.
sdk_py() {
	printf '%s\n' "$1" | docker exec -i -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of "${2:-m1}"):7400" \
		-e "NCA_API_KEY=$(cat "$KEY_FILE")" "$(ctr client)" timeout 300 python3 - 2>>"$LOG"
}

# ── steps ─────────────────────────────────────────────────────────────────────────────────

# voters_are N: the cluster has exactly N Raft voters.
voters_are() { [ "$(nca_q cluster status | python3 "$HERE/lj.py" len voter_ids)" = "$1" ]; }

# join_machine M ROLE [JOIN FLAGS...]: invite on m1 (ROLE worker|controller), join M with the token.
join_machine() {
	local m=$1 role=$2 out join t0 peer label=()
	shift 2
	# v2.md 11.4: labels are only for role worker (a controller invite with --label is invalid).
	[ "$role" = worker ] && label=(--label live=worker)
	peer=$(member_controller "$m") || { DETAIL="no member controller to invite from"; return 1; }
	out=$(nca_on "$peer" machine invite --role "$role" "${label[@]}") || { DETAIL="machine invite --role $role failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { DETAIL="no value in the invite output"; return 1; }
	t0=$(now_ms)
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of "$peer"):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG" || { DETAIL="join $m ($role) failed"; return 1; }
	timing "join-$m-$role" "$t0"
}

# joined M: the machine is a member of a cluster now (not uninitialised, not left).
joined() { mx "$1" nca status 2>/dev/null | grep -q '^role '; }

step1() {
	local m out key t0
	t0=$(now_ms)
	for m in "${MACHINES[@]}"; do
		# The README quickstart (step Q) may have installed some machines and initialised m1 already.
		mx "$m" test -S /run/nca/nca.sock || mx "$m" nca install >>"$LOG" 2>&1 || { DETAIL="nca install on $m"; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { DETAIL="no /run/nca/nca.sock on $m"; return 1; }
	done
	timing "install-x${#MACHINES[@]}" "$t0"
	if [ -s "$KEY_FILE" ] && joined m1; then
		log "m1 is initialised already (README quickstart); keeping its key"
	else
		t0=$(now_ms)
		out=$(MX_TIMEOUT=180 nca_on m1 init --name live --advertise "$(ip_of m1):7400") || { DETAIL="nca init failed"; return 1; }
		timing init "$t0"
		key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { DETAIL="no api_key in the init output"; return 1; }
		(umask 077 && printf '%s\n' "$key" >"$KEY_FILE") || { DETAIL="cannot store the API key"; return 1; }
	fi
	joined m2 || join_machine m2 controller --ingress || return 1
	joined m3 || join_machine m3 worker || return 1
	if [ -n "$(ip_of m4 2>/dev/null)" ] && printf '%s\n' "${MACHINES[@]}" | grep -qx m4; then
		joined m4 || join_machine m4 controller || return 1
	fi
	wait_until 180 "${#MACHINES[@]} machines active" machines_ready "${#MACHINES[@]}" ||
		{ DETAIL="machines did not show ${#MACHINES[@]} active in 180s"; return 1; }
	if [ "${#MACHINES[@]}" = 4 ]; then
		wait_until 120 "three voters" voters_are 3 || { DETAIL="cluster status does not show 3 voters after 3 controllers joined"; return 1; }
	fi
	DETAIL="init m1, joined m2 (controller, ingress), m3 (worker), m4 (controller); ${#MACHINES[@]} active"
}

step2() {
	mkdir -p "$CTX_HOME"
	HOME=$CTX_HOME "$NCA_BIN" context add live --endpoint "$(ip_of m1):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1 ||
		{ DETAIL="context add failed"; return 1; }
	[ "$(stat -c %a "$CTX_HOME/.config/nca/contexts.json")" = 600 ] || { DETAIL="contexts.json is not 0600"; return 1; }
	[ "$(hnca machines | python3 "$HERE/lj.py" count)" = "${#MACHINES[@]}" ] || { DETAIL="remote machines did not list ${#MACHINES[@]}"; return 1; }
	hnca cluster status >>"$LOG" || { DETAIL="remote cluster status failed"; return 1; }
	# The SDK from the client container (Python 3.11, SDK source only): Cluster(endpoint, api_key=).status().
	local st
	st=$(sdk_py 'from nabedra_container_apps import Cluster
import os
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    s = c.status()
    print(s.name, s.machine_count, len(s.voter_ids), s.quorum_available)') || { DETAIL="SDK Cluster.status() from the client container failed"; return 1; }
	case $st in
	*" ${#MACHINES[@]} 3 True") ;;
	*) DETAIL="SDK status unexpected: $st"; return 1 ;;
	esac
	start_events
	DETAIL="host CLI over TLS with the init key: ${#MACHINES[@]} machines, cluster status; SDK status from the client container"
}

step3() {
	deploy_web 2 1 || { DETAIL="app deploy --wait failed"; return 1; }
	app_ready web 2 || { DETAIL="web not ready with 2 pods"; return 1; }
	DETAIL="web deployed from JSON, 2 pods ready"
}

step4() {
	local m bad=""
	for m in m1 m2; do
		wait_until 90 "route via $m" route_has web.live.test "$(ip_of "$m")" web-1- || bad="$bad $m"
	done
	[ -z "$bad" ] || { DETAIL="route web.live.test does not answer via:$bad"; return 1; }
	DETAIL="web.live.test answers via m1 and m2"
}

step5() {
	local rev gen hist machines
	# An identical redeploy is a no-op (v2.md 8, SDK-03): action unchanged, no new revision,
	# generation, history entry or rollout.
	deploy_web 2 1 || { DETAIL="baseline deploy failed"; return 1; }
	rev=$(cluster_revision) && gen=$(app_generation web) && hist=$(history_count web) || { DETAIL="cannot read the baseline"; return 1; }
	web_app 2 1 | on_m1 live-web.json && deploy_nowait live-web.json || { DETAIL="identical redeploy failed"; return 1; }
	[ "$(last_deploy action)" = unchanged ] || { DETAIL="identical redeploy: action $(last_deploy action), not unchanged"; return 1; }
	[ "$(cluster_revision)" = "$rev" ] && [ "$(app_generation web)" = "$gen" ] && [ "$(history_count web)" = "$hist" ] ||
		{ DETAIL="identical redeploy changed the revision, generation or history"; return 1; }
	deploy_web 3 1 || { DETAIL="redeploy with scale 3 failed"; return 1; }
	wait_until 120 "web x3" app_ready web 3 || { DETAIL="not 3 ready pods"; return 1; }
	machines=$(nca_on m1 app pods web | python3 -c 'import json,sys; print(" ".join(sorted(p["machine_id"] for p in json.load(sys.stdin)["items"])))')
	log "web x3 placed on: $machines"
	[ "$(app_generation web)" = "$gen" ] || { DETAIL="scaling by redeploy started a new generation"; return 1; }
	deploy_web 2 1 || { DETAIL="redeploy with scale 2 failed"; return 1; }
	wait_until 120 "web x2" app_ready web 2 || { DETAIL="not back to 2 ready pods"; return 1; }
	DETAIL="identical redeploy: unchanged (no revision, generation or history); web 2 -> 3 (on $machines) -> 2 by redeploying, no new generation"
}

# step6: rolling update VER 1 -> 2 with requests flowing through both ingress machines.
step6() {
	local failed total gen
	gen=$(app_generation web)
	flow_start web.live.test
	sleep 3
	deploy_web 2 2 || { flow_stop; DETAIL="rolling update deploy failed"; return 1; }
	wait_until 120 "web ready on VER=2" app_ready web 2 || { flow_stop; DETAIL="not 2 ready pods after the update"; return 1; }
	wait_until 60 "route serves VER=2" route_has web.live.test "$(ip_of m1)" web-2- || { flow_stop; DETAIL="route does not serve the new generation"; return 1; }
	sleep 3
	flow_stop
	failed=$(flow_failed)
	total=$(flow_total)
	[ "$(app_generation web)" -gt "$gen" ] || { DETAIL="generation did not advance"; return 1; }
	[ "$(history_count web)" -ge 2 ] || { DETAIL="history has fewer than 2 revisions"; return 1; }
	DETAIL="rolled web to VER=2; route serves it; history recorded; requests during the rollout: $failed failed, $(flow_slow 1) slower than 1 s, slowest $(flow_maxlat) s, of $total"
	[ "$failed" = 0 ] || { DETAIL="$DETAIL"; return 1; }
}

# step6b: rolling update to another image (nginx stable -> mainline), requests flowing.
step6b() {
	local failed total before after
	site_app nginx:stable-alpine | on_m1 live-site.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-site.json --wait 300s >>"$LOG" || { DETAIL="site deploy failed"; return 1; }
	wait_until 90 "site route" route_has site.live.test "$(ip_of m1)" "nginx" || { DETAIL="site route does not answer"; return 1; }
	before=$(curl -sSI -m 5 -H 'Host: site.live.test' "http://$(ip_of m1)/" | tr -d '\r' | awk -F': ' 'tolower($1)=="server" {print $2}')
	flow_start site.live.test
	sleep 3
	site_app nginx:mainline-alpine | on_m1 live-site.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-site.json --wait 300s >>"$LOG" || { flow_stop; DETAIL="site image update failed"; return 1; }
	wait_until 60 "site ready x2" app_ready site 2 || { flow_stop; DETAIL="site not 2 ready after the image update"; return 1; }
	sleep 3
	flow_stop
	failed=$(flow_failed)
	total=$(flow_total)
	after=$(curl -sSI -m 5 -H 'Host: site.live.test' "http://$(ip_of m1)/" | tr -d '\r' | awk -F': ' 'tolower($1)=="server" {print $2}')
	DETAIL="site nginx:stable-alpine ($before) -> nginx:mainline-alpine ($after); requests during the rollout: $failed failed, $(flow_slow 1) slower than 1 s, slowest $(flow_maxlat) s, of $total"
	[ "$before" != "$after" ] || { DETAIL="$DETAIL; the Server header did not change"; return 1; }
	[ "$failed" = 0 ] || return 1
}

# step7: stop / start / restart. Stop keeps the declaration; start brings the pods back; restart
# is a new generation of the same revision.
# event_head: the id of the newest retained event (pages through the log by cursor).
event_head() {
	local c=0 out n
	while :; do
		out=$(nca_q events --cursor "$c" --limit 1000) || return 1
		n=$(printf '%s' "$out" | python3 "$HERE/lj.py" count)
		[ "$n" = 0 ] && break
		c=$(printf '%s' "$out" | python3 -c 'import json,sys; print(json.load(sys.stdin)["items"][-1]["id"])')
		[ "$n" -lt 1000 ] && break
	done
	echo "$c"
}
# events_since CURSOR TYPES [APP]: the types of the events after CURSOR, in order, one line.
events_since() {
	nca_q events --cursor "$1" --types "$2" --limit 1000 | python3 -c '
import json, sys
app = sys.argv[1] if len(sys.argv) > 1 else ""
print(" ".join(e["type"] for e in json.load(sys.stdin)["items"] if not app or e.get("app_id") == app))' "${3:-}"
}

step7() {
	local gen rev cur seq
	cur=$(event_head)
	nca_on m1 app stop web >>"$LOG" || { DETAIL="app stop failed"; return 1; }
	wait_until 120 "web stopped" app_stopped web || { DETAIL="web still has running pods"; return 1; }
	wait_until 60 "route down" route_down web.live.test "$(ip_of m1)" || { DETAIL="route still answers while stopped"; return 1; }
	# Deploying the same declaration again does not start a stopped app (SDK-05).
	web_app 2 2 | on_m1 live-web.json && deploy_nowait live-web.json || { DETAIL="redeploy while stopped failed"; return 1; }
	app_stopped web || { DETAIL="an identical redeploy started the stopped app"; return 1; }
	nca_on m1 app start web >>"$LOG" || { DETAIL="app start failed"; return 1; }
	wait_until 180 "web started" app_ready web 2 || { DETAIL="web not ready again after start"; return 1; }
	wait_until 60 "route back" route_has web.live.test "$(ip_of m1)" web-2- || { DETAIL="route not back after start"; return 1; }
	# Events (v2.md 12.2): one app.stopped when the last pod is gone, then app.ready after the start.
	seq=$(events_since "$cur" app.stopped,app.ready web)
	log "web events during stop/start: $seq"
	[ "$(printf '%s\n' "$seq" | tr ' ' '\n' | grep -c '^app.stopped$')" = 1 ] || { DETAIL="expected exactly one app.stopped, got: $seq"; return 1; }
	[ "${seq##* }" = app.ready ] && [ "${seq%% *}" = app.stopped ] || { DETAIL="expected app.stopped first and app.ready last, got: $seq"; return 1; }
	gen=$(app_generation web)
	rev=$(cluster_revision)
	nca_on m1 app restart web | tee "$WORK/last-deploy.json" >>"$LOG" || { DETAIL="app restart failed"; return 1; }
	[ "$(last_deploy action)" = restarted ] || { DETAIL="restart answered action $(last_deploy action)"; return 1; }
	wait_until 180 "web restarted" app_ready web 2 || { DETAIL="web not ready after restart"; return 1; }
	[ "$(app_generation web)" -gt "$gen" ] || { DETAIL="restart did not start a new generation"; return 1; }
	[ "$(cluster_revision)" = "$rev" ] || { DETAIL="restart changed the cluster revision"; return 1; }
	DETAIL="stop: no pods, route down, identical redeploy keeps it stopped; start: 2 ready, route back; restart: generation $gen -> $(app_generation web), revision unchanged"
}

SECRET_VALUE="live-$RANDOM-$RANDOM-$RANDOM"

step8() {
	local want got
	printf '%s' "$SECRET_VALUE" | nca_on m1 secret set live-secret --value-stdin >>"$LOG" || { DETAIL="secret set failed"; return 1; }
	if nca_on m1 secret get live-secret | grep -qF "$SECRET_VALUE"; then DETAIL="secret get returned the value"; return 1; fi
	client_app | on_m1 live-client.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-client.json --wait 300s >>"$LOG" || { DETAIL="client deploy failed"; return 1; }
	if nca_on m1 app get client | grep -qF "$SECRET_VALUE"; then DETAIL="secret value in the app declaration"; return 1; fi
	want=$(printf '%s\n' "$SECRET_VALUE" | sha256sum | cut -c1-64)
	wait_until 60 "client route" route_has client.live.test "$(ip_of m1)" . /secret || { DETAIL="client route does not answer"; return 1; }
	got=$(fetch client.live.test "$(ip_of m1)" /secret)
	[ "$got" = "$want" ] || { DETAIL="the pod did not get the secret value"; return 1; }
	sleep 8
	route_has client.live.test "$(ip_of m1)" refused /peer || { DETAIL="client reached web without a Connection"; return 1; }
	printf '%s\n' '{"source": "client", "target": "web", "protocol": "tcp", "bidirectional": false, "name": null}' |
		on_m1 live-conn.json &&
		nca_on m1 connection deploy -f /tmp/live-conn.json >>"$LOG" || { DETAIL="connection deploy failed"; return 1; }
	wait_until 90 "client reaches web" route_has client.live.test "$(ip_of m1)" web- /peer ||
		{ DETAIL="client -> web.internal refused despite the Connection"; return 1; }
	[ "$(nca_on m1 connection list | python3 "$HERE/lj.py" count)" = 1 ] || { DETAIL="connection list is not 1"; return 1; }
	nca_on m1 connection remove 'client->web/tcp' >>"$LOG" || { DETAIL="connection remove failed"; return 1; }
	wait_until 90 "client refused again" route_has client.live.test "$(ip_of m1)" refused /peer ||
		{ DETAIL="client still reaches web after the Connection was removed"; return 1; }
	nca_on m1 connection deploy -f /tmp/live-conn.json >>"$LOG" || { DETAIL="connection redeploy failed"; return 1; }
	wait_until 90 "client reaches web again" route_has client.live.test "$(ip_of m1)" web- /peer ||
		{ DETAIL="client -> web.internal refused after the Connection was deployed again"; return 1; }
	DETAIL="secret reached the pod (not in reads); client -> web refused, allowed by a Connection, refused after its removal, allowed again"
}

# step8b: rotating the secret rolls out the apps that reference it; the pod sees the new value.
step8b() {
	local new want gen
	new="rotated-$RANDOM-$RANDOM"
	gen=$(app_generation client)
	printf '%s' "$new" | nca_on m1 secret rotate live-secret --value-stdin >>"$LOG" || { DETAIL="secret rotate failed"; return 1; }
	[ "$(nca_on m1 secret get live-secret | python3 "$HERE/lj.py" get version)" = 2 ] || { DETAIL="secret version is not 2 after rotate"; return 1; }
	want=$(printf '%s\n' "$new" | sha256sum | cut -c1-64)
	wait_until 120 "client serves the rotated secret" route_has client.live.test "$(ip_of m1)" "$want" /secret ||
		{ DETAIL="the pod does not see the rotated secret"; return 1; }
	[ "$(app_generation client)" -gt "$gen" ] || { DETAIL="rotating the secret did not roll the app (generation $gen)"; return 1; }
	wait_until 120 "client ready" app_ready client 1 || { DETAIL="client not ready after the rotation"; return 1; }
	DETAIL="secret rotate: version 2, client generation $gen -> $(app_generation client), pod serves the new value"
}

# step8c: rollback web to the revision that ran VER=1.
step8c() {
	local rev hist
	rev=$(nca_on m1 app history web | python3 "$HERE/lj.py" revision-with VER=1) || { DETAIL="no VER=1 revision in the history"; return 1; }
	hist=$(history_count web)
	nca_on m1 app rollback web "$rev" | tee "$WORK/last-deploy.json" >>"$LOG" || { DETAIL="rollback to revision $rev failed"; return 1; }
	wait_until 180 "web ready" app_ready web 2 || { DETAIL="web not ready after the rollback"; return 1; }
	wait_until 90 "route serves VER=1" route_has web.live.test "$(ip_of m1)" web-1- || { DETAIL="route does not serve VER=1 after rollback to $rev"; return 1; }
	[ "$(history_count web)" -gt "$hist" ] || { DETAIL="rollback did not add a history entry"; return 1; }
	DETAIL="rolled web back to revision $rev (VER=1): route serves it, history $hist -> $(history_count web)"
}

run_succeeded() { # RUN_ID
	local state
	state=$(nca_on m1 cron run get "$1" | python3 "$HERE/lj.py" get state) || return 1
	log "run $1: $state"
	[ "$state" = succeeded ]
}

step9() {
	local run
	tock_cron | on_m1 live-cron.json &&
		nca_on m1 cron deploy -f /tmp/live-cron.json >>"$LOG" || { DETAIL="cron deploy failed"; return 1; }
	run=$(nca_on m1 cron trigger tock | python3 "$HERE/lj.py" get id) || { DETAIL="cron trigger failed"; return 1; }
	wait_until 180 "run $run succeeded" run_succeeded "$run" || { DETAIL="run $run did not succeed in 180s"; return 1; }
	nca_on m1 cron run logs "$run" | python3 "$HERE/lj.py" log-has tock-ran || { DETAIL="run $run logs lack its output"; return 1; }
	[ "$(nca_on m1 cron runs tock | python3 "$HERE/lj.py" count)" -ge 1 ] || { DETAIL="cron runs lists nothing"; return 1; }
	DETAIL="manual-only cron deployed; triggered run $run succeeded with its log"
}

# pods_on MACHINE_ID: the number of pods (all apps) the machine runs, from `nca machine pods`-like data.
pods_on() {
	local app n=0 c
	for app in $(nca_q apps | python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))'); do
		c=$(nca_on m1 app pods "$app" | python3 -c 'import json,sys; print(sum(1 for p in json.load(sys.stdin)["items"] if p["machine_id"]==sys.argv[1]))' "$1") || c=0
		n=$((n + c))
	done
	echo "$n"
}
# pods_on_by_app MACHINE_ID: "app=N ..." for the apps that have a pod there.
pods_on_by_app() {
	local app c out=""
	for app in $(nca_q apps | python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))'); do
		c=$(nca_on m1 app pods "$app" | python3 -c 'import json,sys; print(sum(1 for p in json.load(sys.stdin)["items"] if p["machine_id"]==sys.argv[1]))' "$1") || c=0
		[ "$c" = 0 ] || out="$out $app=$c"
	done
	echo "${out# }"
}
machine_id_of() { nca_q machines | python3 "$HERE/lj.py" machine-id "$(ip_of "$1"):7400"; }
machines_n() { [ "$(nca_q machines | python3 "$HERE/lj.py" count)" = "$1" ]; }
machine_is() { [ "$(nca_q machine get "$1" | python3 "$HERE/lj.py" get status)" = "$2" ]; } # ID STATUS

# step10: drain the worker m3 (its pods move), then remove it.
solo_cmd='mkdir -p /www; echo solo-$(cat /proc/sys/kernel/random/uuid | cut -c1-8) > /www/index.html; exec httpd -f -p 8080 -h /www'
step10() {
	local id before t0 dur tries=0 where out summary failed
	mkdeploy solo 120 --route solo.live.test --health / --cmd "$solo_cmd" || { DETAIL="solo deploy failed"; return 1; }
	# the one-pod app should sit on the machine we drain: restart it until it does (a few tries)
	where=$(machine_of_pod_app solo)
	while [ "$where" != m3 ] && [ "$tries" -lt 4 ]; do
		nca_on m1 app restart solo >>"$LOG" || break
		sleep 5
		wait_until 120 "solo ready" app_ready solo 1
		where=$(machine_of_pod_app solo)
		tries=$((tries + 1))
	done
	log "solo runs on $where after $tries restarts"
	wait_until 60 "solo route" route_has solo.live.test "$(ip_of m1)" solo- || { DETAIL="solo route does not answer"; return 1; }
	id=$(machine_id_of m3) || { DETAIL="m3 not in machines"; return 1; }
	before=$(pods_on_by_app "$id")
	log "pods on m3 ($id) before the drain: $before"
	flow_start web.live.test solo.live.test site.live.test
	sleep 3
	t0=$(now_ms)
	out=$(MX_TIMEOUT=420 nca_on m1 machine drain "$id" --timeout 6m) || { flow_stop; DETAIL="drain of m3 ($id) failed: $out"; return 1; }
	dur=$(($(now_ms) - t0))
	log "drain answer: $(printf '%s' "$out" | tr -d '\n ')"
	timing "drain-m3-[${before}]" "$t0"
	sleep 3
	flow_stop
	summary=$(flow_summary)
	failed=$(flow_failed)
	[ "$(pods_on "$id")" = 0 ] || { DETAIL="pods still on m3 after the drain: $(pods_on_by_app "$id")"; return 1; }
	wait_until 180 "web ready off m3" app_ready web 2 || { DETAIL="web not 2 ready after the drain"; return 1; }
	[ "$(nca_on m1 machine get "$id" | python3 "$HERE/lj.py" get status)" = draining ] || { DETAIL="drained machine is not in status draining"; return 1; }
	nca_on m1 machine remove "$id" >>"$LOG" || { DETAIL="machine remove failed"; return 1; }
	wait_until 120 "m3 gone" machines_n 3 || { DETAIL="machines still lists m3"; return 1; }
	DETAIL="m3 ($id) held [$before]; drain took ${dur} ms; requests through both ingress machines for web (2 pods), site (2) and solo (1 pod, on $where): $summary; machine removed"
	[ "$failed" = 0 ] || return 1
}

# step10b: what the removed machine looks like and that it can be purged, installed and joined again.
# purge_and_rejoin M ROLE: what a removed machine says, `nca uninstall --purge` leaves nothing behind,
# install, join again.
purge_and_rejoin() {
	local m=$1 role=$2 out t0 left
	out=$(mx "$m" nca status 2>&1 | tr '\n' ' ')
	log "$m after remove: $out"
	t0=$(now_ms)
	MX_TIMEOUT=300 mx "$m" nca uninstall --purge >>"$LOG" 2>&1 || { DETAIL="uninstall --purge on $m failed"; return 1; }
	timing "uninstall-purge-$m" "$t0"
	left=$(purge_leftovers "$m")
	[ -z "$left" ] || { DETAIL="left behind on $m after --purge: $left"; return 1; }
	mx "$m" nca install >>"$LOG" 2>&1 || { DETAIL="install after purge failed"; return 1; }
	wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { DETAIL="no socket on $m after reinstall"; return 1; }
	join_machine "$m" "$role" || return 1
	wait_until 120 "4 machines active" machines_ready 4 || { DETAIL="$m did not become active after re-joining"; return 1; }
	DETAIL="$m after removal: '${out:0:100}'; --purge left nothing behind; installed and joined again (new ID $(machine_id_of "$m"))"
}
step10b() { purge_and_rejoin m3 worker; }

# step10e: the second drain, through the SDK (Cluster.machines.drain from the client container),
# with requests flowing, on the rejoined m3 after pods were put on it.
step10e() {
	local id on t0 dur out summary failed tries=0
	deploy_web 4 1 || { DETAIL="web x4 deploy failed"; return 1; }
	site_app nginx:mainline-alpine 4 | on_m1 live-site.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-site.json --wait 300s >>"$LOG" || { DETAIL="site x4 deploy failed"; return 1; }
	id=$(machine_id_of m3) || { DETAIL="m3 not in machines"; return 1; }
	on=$(pods_on_by_app "$id")
	[ -n "$on" ] || { DETAIL="no pod landed on the rejoined m3"; return 1; }
	log "pods on m3 ($id) before the SDK drain: $on"
	flow_start web.live.test solo.live.test site.live.test
	sleep 3
	t0=$(now_ms)
	out=$(sdk_py 'import os, time
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    t = time.time()
    s = c.machines.drain("'"$id"'", timeout="6m")
    print("drain returned", s, "after %.1f s" % (time.time() - t))
    print("machine", c.machines.get("'"$id"'").status)') || { flow_stop; DETAIL="SDK drain of m3 ($id) failed: $out"; return 1; }
	dur=$(($(now_ms) - t0))
	log "sdk drain: $out"
	timing "sdk-drain-m3-[${on}]" "$t0"
	sleep 3
	flow_stop
	summary=$(flow_summary)
	failed=$(flow_failed)
	[ "$(pods_on "$id")" = 0 ] || { DETAIL="pods still on m3 after the drain: $(pods_on_by_app "$id")"; return 1; }
	nca_on m1 machine remove "$id" >>"$LOG" || { DETAIL="machine remove failed"; return 1; }
	wait_until 120 "m3 gone" machines_n 3 || { DETAIL="machines still lists m3"; return 1; }
	DETAIL="SDK machines.drain on m3 ($id) holding [$on]: $(printf '%s' "$out" | head -n 1 | cut -c1-120); took ${dur} ms; requests: $summary; removed"
	[ "$failed" = 0 ] || return 1
}
step10f() { purge_and_rejoin m3 worker; }

# leave_cycle MACHINE ROLE [JOIN FLAGS...]: `nca machine leave` with requests flowing through the
# ingress machines that stay, its own `nca status`, then join again (no purge needed).
leave_cycle() {
	local m=$1 role=$2 id out t0 dur n before ips="" x summary st left
	shift 2
	id=$(machine_id_of "$m") || { DETAIL="$m not in machines"; return 1; }
	for x in m1 m2; do [ "$x" = "$m" ] || ips="$ips $(ip_of "$x")"; done
	before=$(pods_on_by_app "$id")
	n=$(nca_q machines | python3 "$HERE/lj.py" count)
	FLOW_IPS=${ips# } flow_start web.live.test solo.live.test site.live.test
	sleep 3
	t0=$(now_ms)
	out=$(MX_TIMEOUT=420 mx "$m" nca machine leave 2>&1) || { flow_stop; DETAIL="machine leave on $m failed: ${out:0:300}"; return 1; }
	dur=$(($(now_ms) - t0))
	log "leave of $m ($role, id $id, holding [$before]): $out"
	timing "leave-$m-$role" "$t0"
	wait_until 120 "$m gone" machines_n $((n - 1)) || { flow_stop; DETAIL="machines still lists $m after leave"; return 1; }
	sleep 3
	flow_stop
	summary=$(flow_summary)
	st=$(mx "$m" nca status 2>&1 | tr '\n' ' ')
	log "$m status after leave: $st"
	case $st in *"left the cluster"*) ;; *) DETAIL="$m: nca status after the leave does not say it left: $st"; return 1 ;; esac
	left=$(mx "$m" docker ps -a --format '{{.Names}}' | tr '\n' ' ')
	[ -z "${left// /}" ] || { DETAIL="containers left on $m after the leave: $left"; return 1; }
	join_machine "$m" "$role" "$@" || return 1
	wait_until 120 "$n machines active" machines_ready "$n" || { DETAIL="$m did not become active after re-joining"; return 1; }
	wait_until 60 "three voters" voters_are 3 || { DETAIL="voters != 3 after $m re-joined"; return 1; }
	DETAIL="$m ($role, holding [$before]) left in ${dur} ms: no longer listed, its nca status says it left, no containers left; requests meanwhile: $summary; joined again as $(machine_id_of "$m")"
	[ "$(flow_failed)" = 0 ] || return 1
}
step10c() { leave_cycle m3 worker; }
# non-leader controller, then the leader
step10g() {
	local lm victim
	lm=$(leader_machine) || { DETAIL="no leader found"; return 1; }
	victim=m4
	[ "$lm" != m4 ] || victim=m2
	log "leader $lm; leaving the non-leader controller $victim"
	leave_cycle "$victim" controller $([ "$victim" = m2 ] && echo --ingress) || return 1
	DETAIL="non-leader controller $victim: $DETAIL"
}
step10h() {
	local lm
	lm=$(leader_machine) || { DETAIL="no leader found"; return 1; }
	log "leaving the leader $lm"
	leave_cycle "$lm" controller $([ "$lm" = m1 ] || [ "$lm" = m2 ] && echo --ingress) || return 1
	DETAIL="leader $lm: $DETAIL; leader now $(leader_machine)"
}

# purge_leftovers MACHINE: what an `nca uninstall --purge` should have removed but is still there.
purge_leftovers() {
	mx "$1" sh -c '
		docker ps -a --format "{{.Names}} {{.Labels}}" 2>/dev/null | grep -E "nca[.-]" | sed "s/^/container: /"
		docker network ls --format "{{.Name}}" 2>/dev/null | grep -x nca | sed "s/^/network: /"
		nft list tables 2>/dev/null | grep -i nca | sed "s/^/nft: /"
		ip -br link 2>/dev/null | grep -E "^(nca|wg)" | sed "s/^/link: /"
		ls -d /var/lib/nca /etc/nca /run/nca /etc/systemd/system/nca.service 2>/dev/null | sed "s/^/path: /"
		systemctl is-active nca 2>/dev/null | grep -x active | sed "s/^/unit: /"
	' | tr '\n' ';'
}

# step10d: `nca uninstall --purge` on a worker that is running pods, then install and join again.
step10d() {
	local id m3id left t0 on
	# a fresh worker gets no pod by itself: a small app with six pods puts some on it
	mkdeploy loaded 240 --scale 6 --cpu 0.05 --mem 32 --health / --cmd 'mkdir -p /www; echo l > /www/index.html; exec httpd -f -p 8080 -h /www' ||
		{ DETAIL="loaded x6 deploy failed"; return 1; }
	m3id=$(machine_id_of m3) || { DETAIL="m3 not in machines"; return 1; }
	on=$(pods_on "$m3id")
	[ "$on" -ge 1 ] || { DETAIL="no pod landed on the worker m3 (scheduler spread): cannot show a purge under load"; return 1; }
	log "m3 ($m3id) runs $on pods before the purge: $(mx m3 docker ps --format '{{.Names}}' | tr '\n' ' ')"
	t0=$(now_ms)
	MX_TIMEOUT=300 mx m3 nca uninstall --purge >>"$LOG" 2>&1 || { DETAIL="uninstall --purge on a loaded m3 failed"; return 1; }
	timing "uninstall-purge-m3-with-${on}pods" "$t0"
	left=$(purge_leftovers m3)
	[ -z "$left" ] || { DETAIL="left behind on m3 after --purge: $left"; return 1; }
	wait_until 180 "m3 unreachable" machine_is "$m3id" unreachable || { DETAIL="the purged m3 never became unreachable"; return 1; }
	nca_on m1 machine remove "$m3id" --force >>"$LOG" || { DETAIL="machine remove --force of the purged m3 failed"; return 1; }
	mx m3 nca install >>"$LOG" 2>&1 && wait_until 60 "socket on m3" mx m3 test -S /run/nca/nca.sock || { DETAIL="install after purge failed"; return 1; }
	join_machine m3 worker || return 1
	wait_until 120 "4 machines active" machines_ready 4 || { DETAIL="m3 not active after re-joining"; return 1; }
	nca_on m1 app remove loaded >>"$LOG" || { DETAIL="remove loaded failed"; return 1; }
	DETAIL="m3 ($m3id) ran $on pods; --purge left nothing behind (no container, network, nft table, wg device, directory); removed with --force, installed and joined again as $(machine_id_of m3)"
}

# ── second-run steps: logs, crons, pending pods, crash loops, volumes, webhooks, prices ──────

# mkdeploy ID WAIT_SECONDS MKAPP-FLAGS...: build the app JSON, put it on m1, `nca app deploy -f --wait`.
mkdeploy() {
	local id=$1 wait=$2
	shift 2
	python3 "$HERE/mkapp.py" "$id" "$@" | on_m1 "live-$id.json" &&
		MX_TIMEOUT=$((wait + 60)) nca_on m1 app deploy -f "/tmp/live-$id.json" --wait "${wait}s" | tee "$WORK/last-deploy.json" >>"$LOG"
}
# mkdeploy_nowait ID MKAPP-FLAGS...: the same without waiting.
mkdeploy_nowait() {
	local id=$1
	shift
	python3 "$HERE/mkapp.py" "$id" "$@" | on_m1 "live-$id.json" &&
		nca_on m1 app deploy -f "/tmp/live-$id.json" | tee "$WORK/last-deploy.json" >>"$LOG"
}
# mkcron ID MKAPP-FLAGS...: deploy a cron.
mkcron() {
	local id=$1
	shift
	python3 "$HERE/mkapp.py" "$id" --cron "$@" | on_m1 "live-cron-$id.json" &&
		nca_on m1 cron deploy -f "/tmp/live-cron-$id.json" >>"$LOG"
}
pods_json() { nca_q app pods "$1"; }
# pod_summary APP: "id:machine:status:message" per pod, one line.
pod_summary() {
	pods_json "$1" | python3 -c '
import json, sys
print(" | ".join("%s on %s %s%s" % (p["id"], (p["machine_id"] or "-")[-2:], p["status"], (": " + p["message"]) if p.get("message") else "") for p in json.load(sys.stdin)["items"]))'
}
app_field() { nca_q app status "$1" | python3 "$HERE/lj.py" get "$2"; } # APP FIELD
machine_of_pod_app() { # APP: the machine name (m1..m4) of the first placed pod
	local id
	id=$(pods_json "$1" | python3 -c '
import json, sys
pods = [p for p in json.load(sys.stdin)["items"] if p["machine_id"]]
print(next(p for p in sorted(pods, key=lambda p: p["status"] != "ready"))["machine_id"])') || return 1
	machine_name_of_id "$id"
}

# stepL: logs of both streams, --tail, --follow (v2.md 13.2).
stepL() {
	local out n s bad
	mkdeploy logger 120 --route logger.live.test --health / \
		--cmd 'mkdir -p /www; echo ok > /www/index.html; httpd -p 8080 -h /www; i=0; while true; do echo out-$i; echo err-$i >&2; i=$((i+1)); sleep 1; done' ||
		{ DETAIL="logger deploy failed"; return 1; }
	sleep 12
	n=$(nca_on m1 app logs logger --tail 3 | python3 "$HERE/lj.py" count)
	[ "$n" = 3 ] || { DETAIL="--tail 3 returned $n lines"; return 1; }
	for s in stdout stderr; do
		out=$(nca_on m1 app logs logger --stream "$s" --tail 50)
		bad=$(printf '%s\n' "$out" | python3 -c '
import json, sys
want = sys.argv[1]
lines = [json.loads(l) for l in sys.stdin if l.strip()]
other = "err-" if want == "stdout" else "out-"
print(sum(1 for l in lines if l["stream"] != want or l["message"].startswith(other)) + (0 if len(lines) >= 5 else 1000))' "$s")
		[ "$bad" = 0 ] || { DETAIL="--stream $s returned the wrong lines ($bad)"; return 1; }
	done
	out=$(nca_on m1 app logs logger --tail 20)
	printf '%s\n' "$out" | python3 -c '
import json, sys
s = {json.loads(l)["stream"] for l in sys.stdin if l.strip()}
sys.exit(0 if s == {"stdout", "stderr"} else 1)' || { DETAIL="default logs lack one of the streams"; return 1; }
	# follow: lines keep arriving for ten seconds
	mx m1 timeout 12 nca --json app logs logger --follow --tail 1 >"$WORK/follow.out" 2>>"$LOG" || true
	n=$(grep -c '"message"' "$WORK/follow.out")
	[ "$n" -ge 12 ] || { DETAIL="--follow delivered only $n lines in 12 s"; return 1; }
	DETAIL="--tail 3 gives 3 lines; --stream stdout and stderr are exact; both streams by default; --follow delivered $n lines in 12 s"
}

run_state() { nca_q cron run get "$1" | python3 "$HERE/lj.py" get state; }
run_is() { [ "$(run_state "$1")" = "$2" ]; } # RUN STATE
trigger() { nca_on m1 cron trigger "$1" | python3 "$HERE/lj.py" get id; }

# stepC: a scheduled cron, two runs of one cron at once, a failing cron with retries and its exit code.
stepC() {
	local r1 r2 f n sch t0
	mkcron sched --schedule 1m --cmd 'echo sched-ran' || { DETAIL="scheduled cron deploy failed"; return 1; }
	mkcron slow --cmd 'echo slow-start; sleep 40; echo slow-done' --timeout-s 120 || { DETAIL="slow cron deploy failed"; return 1; }
	r1=$(trigger slow) || { DETAIL="first trigger failed"; return 1; }
	sleep 2
	r2=$(trigger slow) || { DETAIL="second trigger while a run is active failed (not a conflict, v2.md 11.10)"; return 1; }
	[ "$r1" != "$r2" ] || { DETAIL="the second trigger returned the first run"; return 1; }
	wait_until 90 "both runs running" sh -c "[ \"\$(cd /; docker exec $(ctr m1) nca --json cron runs slow --state running | python3 $HERE/lj.py count)\" = 2 ]" ||
		{ DETAIL="two runs of one cron were not running at once ($(nca_on m1 cron runs slow | python3 -c 'import json,sys; print([r["state"] for r in json.load(sys.stdin)["items"]])'))"; return 1; }
	wait_until 120 "slow runs succeeded" sh -c "[ \"\$(docker exec $(ctr m1) nca --json cron runs slow --state succeeded | python3 $HERE/lj.py count)\" = 2 ]" ||
		{ DETAIL="the two concurrent runs did not both succeed"; return 1; }
	nca_on m1 cron run logs "$r2" | python3 "$HERE/lj.py" log-has slow-done || { DETAIL="run $r2 logs lack slow-done"; return 1; }
	# a failing cron with retries: the run's exit_code and attempt
	mkcron failing --retries 1 --cmd 'echo failing-out; exit 3' || { DETAIL="failing cron deploy failed"; return 1; }
	t0=$(now_ms)
	f=$(trigger failing) || { DETAIL="trigger failing failed"; return 1; }
	wait_until 240 "failing run failed" run_is "$f" failed || { DETAIL="failing run is $(run_state "$f") after 240 s"; return 1; }
	timing "cron-failed-run-after-retry" "$t0"
	n=$(nca_on m1 cron run get "$f" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["exit_code"], d["attempt"])')
	[ "$n" = "3 2" ] || { DETAIL="failing run: exit_code and attempt are '$n', expected '3 2'"; return 1; }
	nca_on m1 cron run logs "$f" | python3 "$HERE/lj.py" log-has failing-out || { DETAIL="failing run logs lack its output"; return 1; }
	# the schedule: at least one run of `sched` without any trigger (waits up to 150 s)
	wait_until 150 "a scheduled run" sh -c "[ \"\$(docker exec $(ctr m1) nca --json cron runs sched | python3 $HERE/lj.py count)\" -ge 1 ]" ||
		{ DETAIL="the 1m schedule produced no run in 150 s"; return 1; }
	sch=$(nca_on m1 cron runs sched | python3 -c 'import json,sys; print([r["state"] for r in json.load(sys.stdin)["items"]])')
	DETAIL="two triggers of one cron ran at once ($r1, $r2) and both succeeded; failing cron: exit_code 3 after attempt 2; 1m schedule ran: $sch"
}

# stepP: a pod that fits nowhere is listed pending with its reason (decision 31).
stepP() {
	local out ok
	mkdeploy_nowait big --cpu 1.5 --scale 6 --health / --cmd 'mkdir -p /www; echo big > /www/index.html; exec httpd -f -p 8080 -h /www' ||
		{ DETAIL="big deploy failed"; return 1; }
	wait_until 120 "pending pods" sh -c "[ \"\$(docker exec $(ctr m1) nca --json app status big | python3 $HERE/lj.py get pending_pods)\" -ge 1 ]" ||
		{ DETAIL="no pending pod after 120 s: $(nca_q app status big | tr -d '\n ')"; return 1; }
	out=$(pods_json big)
	ok=$(printf '%s' "$out" | python3 -c '
import json, sys
pend = [p for p in json.load(sys.stdin)["items"] if p["machine_id"] is None]
good = [p for p in pend if p["status"] == "pending" and not p["ready"] and "no machine has room" in (p["message"] or "")]
print(len(pend), len(good), (pend[0]["message"] if pend else ""))')
	log "pending pods of big: $ok"
	case $ok in "0 "* | *" 0 "*) DETAIL="pending pods lack the reason: $ok"; return 1 ;; esac
	mx m1 nca app pods big >>"$LOG" 2>&1
	mx m1 nca app status big >>"$LOG" 2>&1
	DETAIL="app big (6 x 1.5 CPU): $(app_field big ready_pods) ready, $(app_field big pending_pods) pending; pending pod: ${ok#* * }"
	nca_on m1 app remove big >>"$LOG" || { DETAIL="$DETAIL; remove failed"; return 1; }
}

# stepCL: a crash loop and a killed container.
stepCL() {
	local m name cur t0 seq
	mkdeploy_nowait crash --health / --cmd 'echo boom; exit 1' || { DETAIL="crash deploy failed"; return 1; }
	wait_until 180 "crash loop reported" sh -c "docker exec $(ctr m1) nca --json app pods crash | grep -q 'exited with code 1'" ||
		{ DETAIL="the crashing pod never reported 'exited with code 1': $(pod_summary crash)"; return 1; }
	sleep 20
	log "crash status: $(nca_q app status crash | tr -d '\n ')"
	log "crash pods: $(pod_summary crash)"
	mx m1 nca app status crash >>"$LOG" 2>&1
	local state msg
	state=$(app_field crash state)
	msg=$(app_field crash message)
	nca_q events --types 'pod.failed,app.degraded' --limit 1000 | python3 -c '
import json,sys
print([ (e["type"], (e["data"] or {}).get("message") or (e["data"] or {}).get("reason")) for e in json.load(sys.stdin)["items"] if e.get("app_id") == "crash"][-3:])' >>"$LOG" 2>&1
	nca_on m1 app remove crash >>"$LOG" 2>&1
	# a container that is killed is restarted and reported
	m=$(machine_of_pod_app web) || { DETAIL="crash: $state / $msg; no web pod"; return 1; }
	name=$(mx "$m" docker ps --format '{{.Names}}' | grep '^nca-web-' | head -n 1)
	[ -n "$name" ] || { DETAIL="no web container on $m"; return 1; }
	cur=$(event_head)
	t0=$(now_ms)
	mx "$m" docker kill "$name" >>"$LOG" 2>&1 || { DETAIL="docker kill of $name on $m failed"; return 1; }
	wait_until 120 "web ready again" app_ready web 2 || { DETAIL="web not 2 ready after killing $name"; return 1; }
	timing "killed-container-ready-again" "$t0"
	sleep 5
	seq=$(events_since "$cur" pod.failed,pod.started,pod.ready,app.degraded,app.ready web | tr ' ' ',')
	log "events after killing $name: $seq"
	case $seq in *pod.failed*) ;; *) DETAIL="no pod.failed event after killing $name: $seq"; return 1 ;; esac
	DETAIL="crash loop status: state=$state message='$msg'; killed $name on $m: restarted, ready again; events: $seq"
}

# stepV: a local persistent volume survives restart and redeploy; growth; refused growth; retained after removal.
volume_cmd='n=$(cat /data/count 2>/dev/null || echo 0); echo $((n+1)) > /data/count; cp /data/count /data/index.html; exec httpd -f -p 8080 -h /data'
volume_app() { # SIZE_MIB [ENV]
	mkdeploy_nowait vol --route vol.live.test --health / --cmd "$volume_cmd" --volume "/data:data:persistent:$1" ${2:+--env "$2"}
}
vol_machine_allocated_disk() { nca_q machine get "$1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["resources"]["allocated"]["disk"])'; }
stepV() {
	local vm vid d0 d1 out defect=""
	volume_app 64 || { DETAIL="vol deploy failed"; return 1; }
	wait_until 120 "vol ready" app_ready vol 1 || { DETAIL="vol not ready"; return 1; }
	wait_until 60 "vol answers 1" route_has vol.live.test "$(ip_of m1)" '^1$' || { DETAIL="vol did not answer 1: $(fetch vol.live.test "$(ip_of m1)")"; return 1; }
	vm=$(machine_of_pod_app vol) || { DETAIL="no vol pod"; return 1; }
	vid=$(machine_id_of "$vm")
	nca_on m1 app restart vol >>"$LOG" || { DETAIL="restart vol failed"; return 1; }
	wait_until 120 "vol restarted: 2" route_has vol.live.test "$(ip_of m1)" '^2$' || { DETAIL="data lost or not restarted: restart did not give 2 (got $(fetch vol.live.test "$(ip_of m1)"))"; return 1; }
	volume_app 64 X=2 || { DETAIL="vol redeploy failed"; return 1; }
	wait_until 180 "vol redeployed: 3" route_has vol.live.test "$(ip_of m1)" '^3$' || { DETAIL="data lost across the redeploy (got $(fetch vol.live.test "$(ip_of m1)"))"; return 1; }
	[ "$(machine_of_pod_app vol)" = "$vm" ] || { DETAIL="the pod moved from $vm"; return 1; }
	# growth 64 -> 128 MiB: accepted, counted in the machine's allocated disk at once
	d0=$(vol_machine_allocated_disk "$vid")
	volume_app 128 X=2 || { DETAIL="growth to 128 MiB refused"; return 1; }
	sleep 3
	d1=$(vol_machine_allocated_disk "$vid")
	[ $((d1 - d0)) = $((64 * MIB)) ] || { DETAIL="growth did not raise allocated disk by 64 MiB on $vm ($d0 -> $d1)"; return 1; }
	# growth beyond the disk is refused with 409 naming machine and sizes; nothing is committed
	python3 "$HERE/mkapp.py" vol --route vol.live.test --health / --cmd "$volume_cmd" --volume "/data:data:persistent:8388608" --env X=2 | on_m1 live-vol-huge.json
	out=$(mx m1 nca app deploy -f /tmp/live-vol-huge.json 2>&1)
	log "huge growth answer: $out"
	case $out in *conflict* | *disk*) ;; *) DETAIL="growth beyond the disk was not refused: $out"; return 1 ;; esac
	# a drain of the machine holding it is refused and names the app and the volume (decision 46)
	out=$(mx m1 nca machine drain "$vid" --timeout 30s 2>&1)
	log "drain of $vm with a local persistent volume: $out"
	case $out in *"app vol"* | *"app \"vol\""* | *"'vol'"* | *\"vol\"* | *"vol/data"* | *"vol:data"*) ;; *) defect="the drain refusal does not name the app and the volume (decision 46): $out" ;; esac
	[ "$(nca_q machine get "$vid" | python3 "$HERE/lj.py" get status)" = active ] || { DETAIL="machine $vm is not active after the refused drain"; return 1; }
	nca_on m1 app remove vol >>"$LOG" || { DETAIL="remove vol failed"; return 1; }
	nca_on m1 volume status vol data | tee -a "$LOG" | python3 -c '
import json, sys
d = json.load(sys.stdin)
items = d["items"] if isinstance(d, dict) else d
sys.exit(0 if items and all(v["state"] == "retained" for v in items) else 1)' || { DETAIL="volume is not retained after the app was removed"; return 1; }
	DETAIL="counter 1 -> 2 (restart) -> 3 (redeploy): data survived on $vm; growth 64 -> 128 MiB counted at once; 8 TiB refused; drain refused, machine stays active; volume retained after remove"
	[ -z "$defect" ] || { DETAIL="$DETAIL; DEFECT: $defect"; return 1; }
}

# stepPR: a price sheet, costs, costs with a sheet that is not stored.
stepPR() {
	local day rows total1 total2 sheet2
	day=$(date -u +%F)
	printf '%s' '{"currency":"USD","basis":"reserved+burst","rules":[{"match":{"live":"worker"},"cpu_core_hour":"0.012","memory_gib_hour":"0.0016","disk_gib_month":"0"},{"match":{},"cpu_core_hour":"0.040","memory_gib_hour":"0.0050","disk_gib_month":"0.10"}]}' | on_m1 live-prices.json
	nca_on m1 prices deploy -f /tmp/live-prices.json >>"$LOG" || { DETAIL="prices deploy failed"; return 1; }
	nca_on m1 prices get >>"$LOG" || { DETAIL="prices get failed"; return 1; }
	nca_q costs --start "$day" --end "$day" --group-by app_id >"$WORK/costs.json" 2>>"$LOG" || { DETAIL="costs failed"; return 1; }
	rows=$(python3 "$HERE/lj.py" count <"$WORK/costs.json")
	[ "$rows" -ge 1 ] || { DETAIL="costs has no rows"; return 1; }
	total1=$(python3 -c 'import json; print(sum(float(r["total"]) for r in json.load(open("'"$WORK"'/costs.json"))["items"]))')
	printf '%s' '{"currency":"EUR","basis":"reserved","rules":[{"match":{},"cpu_core_hour":"1.000","memory_gib_hour":"0.1000","disk_gib_month":"1.00"}]}' | on_m1 live-prices2.json
	total2=$(nca_q costs --start "$day" --end "$day" --group-by app_id --prices /tmp/live-prices2.json 2>>"$LOG" | python3 -c 'import json,sys; print(sum(float(r["total"]) for r in json.load(sys.stdin)["items"]))')
	log "costs: deployed sheet $total1 USD, sheet given with -f $total2 EUR"
	[ "$total2" != "$total1" ] || { DETAIL="costs with another sheet did not change ($total1)"; return 1; }
	[ "$(nca_q prices get | python3 "$HERE/lj.py" get currency)" = USD ] || { DETAIL="the sheet given to costs replaced the deployed one"; return 1; }
	mx m1 nca costs --start "$day" --end "$day" --group-by app_id >>"$LOG" 2>&1
	DETAIL="price sheet deployed; costs by app: $rows rows, total $total1 USD; with --prices another sheet: $total2 (not stored: deployed sheet still USD)"
}

# stepW: cluster webhook with signed deliveries to an https receiver (system roots), refused targets,
# daemon-local webhook.
hook_pki() {
	local d=$WORK/pki
	[ -s "$d/ca.crt" ] && return 0
	mkdir -p "$d"
	openssl req -x509 -newkey rsa:2048 -nodes -keyout "$d/ca.key" -out "$d/ca.crt" -subj /CN=m7-hook-ca -days 2 >>"$LOG" 2>&1 || return 1
	printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >"$d/ext"
	openssl req -newkey rsa:2048 -nodes -keyout "$d/srv.key" -out "$d/srv.csr" -subj /CN=hook >>"$LOG" 2>&1 || return 1
	openssl x509 -req -in "$d/srv.csr" -CA "$d/ca.crt" -CAkey "$d/ca.key" -CAcreateserial -out "$d/srv.crt" -days 2 -extfile "$d/ext" >>"$LOG" 2>&1
}
stepW() {
	local m out n ok
	hook_pki || { DETAIL="could not make the test CA"; return 1; }
	for m in "${MACHINES[@]}"; do
		docker cp "$WORK/pki/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/m7-hook.crt" >>"$LOG" 2>&1 &&
			mx "$m" update-ca-certificates >>"$LOG" 2>&1 || { DETAIL="installing the test CA on $m failed"; return 1; }
	done
	docker cp "$WORK/pki" "$(ctr client):/tmp/pki" >>"$LOG" 2>&1
	docker cp "$HERE/hook_recv.py" "$(ctr client):/tmp/hook_recv.py" >>"$LOG" 2>&1
	docker exec "$(ctr client)" sh -c 'rm -f /tmp/hook.log; pkill -f hook_recv.py; true' >>"$LOG" 2>&1
	docker exec -d -e PYTHONPATH=/sdk/src "$(ctr client)" python3 /tmp/hook_recv.py >>"$LOG" 2>&1
	sleep 2
	out=$(sdk_py 'import os
from nabedra_container_apps import Cluster, Webhook, Secret, ValidationError, App, PodSpec
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    c.secrets.set("ops-webhook-key", "m7-hook-secret")
    d = c.webhooks.deploy(Webhook("ops", url="https://'"$CLIENT_IP"':8443/", events=["app.*", "pod.failed"], secret=Secret("ops-webhook-key")))
    print("deployed", d.action)
    t = c.webhooks.test("ops")
    print("test", t.ok, t.message)
    for url in ("https://169.254.169.254/latest", "https://localhost:8443/", "https://127.0.0.1:9443/", "https://'"$(ip_of m1)"':7400/hook", "https://2130706433/"):
        try:
            c.webhooks.deploy(Webhook("bad", url=url, events=["app.*"], secret=Secret("ops-webhook-key")))
            print("ACCEPTED", url)
        except ValidationError as e:
            print("refused", url, "|", e.path, "|", str(e)[:100])
    spec = PodSpec("busybox:stable", cpu=0.05, memory="32Mi", health="/", command=["sh", "-c", "mkdir -p /www && echo ok > /www/index.html && exec httpd -f -p 8080 -h /www"])
    c.apps.deploy(App("hookprobe", pod_spec=spec)).wait_ready(timeout="2m")
    c.apps.remove("hookprobe")') || { DETAIL="webhook SDK script failed: $out"; return 1; }
	log "webhook script: $out"
	case $out in *ACCEPTED*) DETAIL="a refused webhook target was accepted: $out"; return 1 ;; esac
	sleep 12
	n=$(docker exec "$(ctr client)" sh -c 'wc -l < /tmp/hook.log' 2>>"$LOG")
	ok=$(docker exec "$(ctr client)" python3 -c '
import json
rows = [json.loads(l) for l in open("/tmp/hook.log")]
print(len(rows), sum(1 for r in rows if r["verified"]), sorted({r["type"] for r in rows}))')
	log "webhook deliveries: $ok"
	case $ok in "0 "*) DETAIL="no delivery arrived"; return 1 ;; esac
	[ "$(printf '%s' "$ok" | awk '{print $1}')" = "$(printf '%s' "$ok" | awk '{print $2}' | tr -d ',')" ] || { DETAIL="some deliveries failed signature verification: $ok"; return 1; }
	# daemon-local webhook on m1 (http allowed): receiver in the inner engine, `nca webhook`
	mx m1 docker rm -f m7-localhook >>"$LOG" 2>&1
	mx m1 docker run -d --name m7-localhook --network host busybox:stable sh -c 'while true; do printf "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n" | nc -l -p 9099; done' >>"$LOG" 2>&1 || { DETAIL="local receiver did not start"; return 1; }
	sleep 2
	mx m1 nca webhook create --name m7local --url http://127.0.0.1:9099/ --events 'daemon.*' >>"$LOG" 2>&1 || { DETAIL="nca webhook create failed"; return 1; }
	mx m1 nca webhook test m7local >>"$LOG" 2>&1 || { DETAIL="nca webhook test failed"; return 1; }
	mx m1 nca webhook list >>"$LOG" 2>&1
	mx m1 nca webhook deliveries m7local >>"$LOG" 2>&1
	mx m1 nca webhook create --name badlocal --url http://127.0.0.1:7400/ --events 'daemon.*' >>"$LOG" 2>&1 && { DETAIL="a local webhook on the daemon's own port was accepted"; return 1; }
	mx m1 nca webhook delete m7local >>"$LOG" 2>&1
	mx m1 docker rm -f m7-localhook >>"$LOG" 2>&1
	DETAIL="webhook ops: $ok signed deliveries received and verified; refused: metadata IP, localhost, loopback, daemon port, decimal IP; daemon-local webhook test delivered"
}

# ── failover ──────────────────────────────────────────────────────────────────────────────

CONTROLLERS="m1 m2 m4"
# machine_name_of_id ID: m1..m4 from the machine's advertise address.
machine_name_of_id() {
	local addr ip
	addr=$(nca_on "$(other_controller "")" machine get "$1" | python3 "$HERE/lj.py" get address) || return 1
	ip=${addr%%:*}
	printf 'm%d' $((${ip##*.} - 10))
}
# other_controller VICTIM: a controller that is not VICTIM (and answers).
other_controller() {
	local m
	for m in $CONTROLLERS; do
		[ "$m" != "$1" ] && mx "$m" nca --json cluster status >/dev/null 2>&1 && { printf '%s' "$m"; return 0; }
	done
	return 1
}
leader_machine() { # name of the machine that leads
	local id
	id=$(nca_on "$(other_controller "")" cluster status | python3 "$HERE/lj.py" get leader_id) || return 1
	machine_name_of_id "$id"
}
# failover_json OUTPUT: field of the last line (JSON) of failover.py
fo_field() { printf '%s\n' "$1" | tail -n 1 | python3 "$HERE/lj.py" get "$2"; }

# stepF1: the leader's daemon is killed (restarted by systemd), then stopped for good; the cluster
# keeps accepting writes through another controller and the stopped daemon comes back as a follower.
stepF1() {
	local lm out obs probe lid newl
	lm=$(leader_machine) || { DETAIL="no leader found"; return 1; }
	log "leader before: $lm"
	flow_start web.live.test solo.live.test site.live.test
	out=$(python3 "$HERE/failover.py" kill9 "$lm" 30 "$LIVE_PREFIX" 2>>"$LOG")
	printf '%s\n' "$out" >>"$LOG"
	DETAIL="SIGKILL of the leader's daemon on $lm: no leader for $(fo_field "$out" no_leader_s) s, serving again after $(fo_field "$out" recovered_s) s (systemd restarts it after 2 s)"
	[ -n "$(fo_field "$out" recovered_s)" ] || { DETAIL="$DETAIL; never recovered"; return 1; }
	wait_until 60 "machines active" machines_ready "${#MACHINES[@]}" || { DETAIL="$DETAIL; machines not all active after the restart"; return 1; }
	lm=$(leader_machine) || { DETAIL="no leader after the restart"; return 1; }
	obs=$(other_controller "$lm") || { DETAIL="no other controller"; return 1; }
	lid=$(machine_id_of "$lm")
	out=$(python3 "$HERE/failover.py" stop "$lm" 30 "$LIVE_PREFIX" 2>>"$LOG")
	printf '%s\n' "$out" >>"$LOG"
	newl=$(fo_field "$out" leader)
	DETAIL="$DETAIL; stop of the leader on $lm: new leader $newl after $(fo_field "$out" recovered_s) s"
	{ [ -n "$newl" ] && [ "$newl" != "$lid" ]; } || { DETAIL="$DETAIL; no new leader was elected"; return 1; }
	# The SDK of the client container talks to another controller while the leader is down.
	probe=$(sdk_py 'import os, time
from nabedra_container_apps import Cluster, App, PodSpec
t = time.time()
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    s = c.status()
    assert s.quorum_available, s
    c.secrets.set("fo-probe", "x")
    spec = PodSpec(image="busybox:stable", cpu=0.05, memory="32Mi", health="/", command=["sh", "-c", "mkdir -p /www && echo ok > /www/index.html && exec httpd -f -p 8080 -h /www"])
    d = c.apps.deploy(App("fo-probe", pod_spec=spec))
    d.wait_ready(timeout="2m")
    c.apps.remove("fo-probe")
    c.secrets.remove("fo-probe")
    print("sdk-ok %.1fs" % (time.time() - t))' "$obs") || { DETAIL="$DETAIL; SDK write path through $obs failed while the leader was down"; return 1; }
	DETAIL="$DETAIL; SDK through $obs while it was down: $probe"
	mx "$lm" nca start >>"$LOG" 2>&1 || { DETAIL="$DETAIL; nca start failed"; return 1; }
	wait_until 90 "all machines active" machines_ready "${#MACHINES[@]}" || { DETAIL="$DETAIL; stopped machine did not come back"; return 1; }
	wait_until 60 "three voters" voters_are 3 || { DETAIL="$DETAIL; voters != 3 after start"; return 1; }
	DETAIL="$DETAIL; it came back as a follower (leader stayed $newl)"
	flow_stop
	DETAIL="$DETAIL; requests through both ingress machines during the whole step: $(flow_summary)"
}

# stepF2: the leader's whole container is killed while requests flow through the other ingress
# machine; apps keep running, a new leader is elected, the pods of the lost machine are replaced, and
# the machine comes back when its container starts again.
stepF2() {
	local lm obs out t0 cursor failed total slow maxlat ingress ips="" m
	lm=$(leader_machine) || { DETAIL="no leader found"; return 1; }
	obs=$(other_controller "$lm") || { DETAIL="no other controller"; return 1; }
	for m in m1 m2; do [ "$m" != "$lm" ] && ips="$ips $(ip_of "$m")"; done
	ingress=${ips# }
	cursor=$(event_head)
	FLOW_IPS=$ingress FLOW_TIMEOUT=30 flow_start web.live.test solo.live.test site.live.test
	sleep 3
	t0=$(now_ms)
	out=$(python3 "$HERE/failover.py" dockerkill "$lm" 90 "$LIVE_PREFIX" 2>>"$LOG")
	printf '%s\n' "$out" >>"$LOG"
	# every app back to its full count of ready pods on the surviving machines
	wait_until 120 "web 2 ready" app_ready_on "$obs" web 2 || log "web not back to 2 ready"
	wait_until 120 "site 2 ready" app_ready_on "$obs" site 2 || log "site not back to 2 ready"
	timing "machine-loss-all-apps-ready-again" "$t0"
	sleep 3
	flow_stop
	failed=$(flow_failed); total=$(flow_total); slow=$(flow_slow 1); maxlat=$(flow_maxlat)
	log "F2 flow: $(flow_summary)"
	local lost
	lost=$(nca_on "$obs" events --types machine.suspected,machine.lost --cursor "$cursor" | python3 -c '
import json, sys
t0 = int(sys.argv[1])
print(" ".join("%s+%.0fs" % (e["type"], (e["timestamp"] - t0) / 1000) for e in json.load(sys.stdin)["items"]))' "$t0")
	DETAIL="killed the leader container $lm: new leader $(fo_field "$out" leader) after $(fo_field "$out" recovered_s) s; events [$lost]; requests via ${ingress// /, } meanwhile (timeout 30 s): $failed failed of $total, $slow slower than 1 s, slowest ${maxlat}s"
	# The machine comes back with its container.
	t0=$(now_ms)
	docker start "$(ctr "$lm")" >>"$LOG" 2>&1 || { DETAIL="$DETAIL; docker start failed"; return 1; }
	wait_until 180 "machines active again" machines_ready "${#MACHINES[@]}" || { DETAIL="$DETAIL; $lm did not come back active"; return 1; }
	timing "machine-back-after-docker-start-$lm" "$t0"
	wait_until 60 "three voters" voters_are 3 || { DETAIL="$DETAIL; voters != 3 after the restart"; return 1; }
	mx "$lm" docker ps -a --format '{{.Names}}' | grep -v caddy | grep -q . && log "containers on $lm after restart: $(mx "$lm" docker ps -a --format '{{.Names}} {{.Status}}' | tr '\n' ';')"
	return 0
}
app_ready_on() { nca_on "$1" app status "$2" | python3 "$HERE/lj.py" app-ready "$3"; } # MACHINE APP N

step11() {
	rm -f "$WORK/backup.db" "$WORK/restore-authority.json"
	mx m1 rm -f /tmp/live-backup.db
	nca_on m1 cluster backup -o /tmp/live-backup.db >>"$LOG" || { DETAIL="local backup failed"; return 1; }
	[ "$(mx m1 head -c 15 /tmp/live-backup.db)" = "SQLite format 3" ] || { DETAIL="local backup is not an SQLite file"; return 1; }
	hnca cluster backup -o "$WORK/backup.db" >>"$LOG" || { DETAIL="remote backup failed"; return 1; }
	[ "$(head -c 15 "$WORK/backup.db")" = "SQLite format 3" ] || { DETAIL="remote backup is not an SQLite file"; return 1; }
	hnca cluster restore-authority --out "$WORK/restore-authority.json" >>"$LOG" || { DETAIL="restore-authority failed"; return 1; }
	DETAIL="backup on m1 (socket) and from the host (GET /v2/backup); restore authority exported"
}

# stepU: usage rows exist after the apps have run for a few minutes (`nca usage`), per app and per machine.
stepU() {
	local day rows apps
	day=$(date -u +%F)
	rows=$(nca_q usage --start "$day" --end "$day" | python3 "$HERE/lj.py" count)
	[ "$rows" -ge 1 ] || { DETAIL="nca usage shows no rows"; return 1; }
	apps=$(nca_q usage --start "$day" --end "$day" | python3 -c 'import json,sys; print(" ".join(sorted((r["group"].get("app_id") or "idle") + "=" + str(r["pod_ms"] // 1000) + "s" for r in json.load(sys.stdin)["items"])))')
	nca_q usage --start "$day" --end "$day" --group-by machine_id | python3 "$HERE/lj.py" count | grep -qv '^0$' || { DETAIL="no usage rows by machine"; return 1; }
	DETAIL="nca usage: $rows rows by app ($apps)"
}

# stepE: the events seen. The follower of step 2 (`nca events --follow` through the context) must have
# captured strictly increasing ids; the retained log (page mode) must hold the types the run caused.
# event_all: the whole retained log as {"items": [...]} in $WORK/events-page.json, read page by page.
event_all() {
	local c=0 out n
	: >"$WORK/events-all.ndjson"
	while :; do
		out=$(nca_q events --cursor "$c" --limit 1000 2>>"$LOG") || return 1
		n=$(printf '%s' "$out" | python3 "$HERE/lj.py" count)
		[ "$n" = 0 ] && break
		printf '%s' "$out" | python3 -c 'import json,sys; [print(json.dumps(e)) for e in json.load(sys.stdin)["items"]]' >>"$WORK/events-all.ndjson"
		c=$(tail -n 1 "$WORK/events-all.ndjson" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
		[ "$n" -lt 1000 ] && break
	done
	python3 -c 'import json,sys; print(json.dumps({"items": [json.loads(l) for l in open(sys.argv[1]) if l.strip()]}))' "$WORK/events-all.ndjson" >"$WORK/events-page.json"
}
stepE() {
	local missing="" t seen follower f
	event_all || { DETAIL="nca events (page) failed"; return 1; }
	for t in app.created app.updated app.ready app.stopped pod.scheduled pod.started pod.ready pod.draining pod.stopped \
		route.ready machine.joined machine.drained machine.left machine.suspected machine.lost run.started run.succeeded run.failed pod.failed; do
		python3 - "$t" "$WORK/events-page.json" <<'EOF' || missing="$missing $t"
import json, sys
types = {e["type"] for e in json.load(open(sys.argv[2]))["items"]}
sys.exit(0 if sys.argv[1] in types else 1)
EOF
	done
	seen=$(python3 - "$WORK/events-page.json" <<'EOF'
import json, sys, collections
c = collections.Counter(e["type"] for e in json.load(open(sys.argv[1]))["items"])
print(",".join(f"{k}={v}" for k, v in sorted(c.items())))
EOF
)
	log "events seen: $seen"
	# each follower: strictly increasing ids and no id missing between its first and its last
	# (compared with the retained log); a follower whose endpoint was killed for good ends early.
	follower=""
	for f in events events2; do
		follower="$follower $f: $(python3 - "$WORK/$f.ndjson" "$WORK/events-page.json" <<'EOF'
import json, sys
ids = [json.loads(l)["id"] for l in open(sys.argv[1]) if l.strip().startswith("{")]
log = [e["id"] for e in json.load(open(sys.argv[2]))["items"]]
ok = ids == sorted(set(ids))
if ids:
    gaps = [i for i in log if ids[0] <= i <= ids[-1] and i not in set(ids)]
else:
    gaps = []
print(f"{len(ids)} events, ids {'strictly increasing' if ok else 'NOT increasing'}, {len(gaps)} missing between its first and last{' ' + str(gaps[:8]) if gaps else ''}; last {ids[-1] if ids else None} of {log[-1] if log else None}")
sys.exit(0 if ids and ok and not gaps else 1)
EOF
)" || { DETAIL="a --follow stream is empty, out of order or has gaps:$follower; err: $(tail -c 200 "$WORK/$f.err" 2>/dev/null | tr '\n' ' ')"; return 1; }
	done
	[ -z "$missing" ] || { DETAIL="event types never seen:$missing"; return 1; }
	DETAIL="followers:$follower; retained log has every type the run caused"
}

# step_sdk_live: the SDK live tests (sdk/python/tests/live) from the client container (Python 3.11
# and the SDK source only), against m1, with the route hosts and the other controllers' endpoints.
# stepR: back to two pods for web and site before the failover steps.
stepR() {
	deploy_web 2 1 || { DETAIL="web x2 failed"; return 1; }
	site_app nginx:mainline-alpine 2 | on_m1 live-site.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-site.json --wait 300s >>"$LOG" || { DETAIL="site x2 failed"; return 1; }
	wait_until 180 "web x2" app_ready web 2 && wait_until 180 "site x2" app_ready site 2 || { DETAIL="web or site not at 2 ready"; return 1; }
	DETAIL="web and site back to 2 pods"
}

# stepZ: `nca uninstall --purge` on every machine leaves nothing behind; a machine can be installed
# and used again (a one-machine cluster and a joined worker).
stepZ() {
	local m left out
	for m in "${MACHINES[@]}"; do
		MX_TIMEOUT=300 mx "$m" nca uninstall --purge >>"$LOG" 2>&1 || { DETAIL="purge of $m failed"; return 1; }
		left=$(purge_leftovers "$m")
		[ -z "$left" ] || { DETAIL="left behind on $m after --purge: $left"; return 1; }
	done
	for m in m1 m2; do
		mx "$m" nca install >>"$LOG" 2>&1 && wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { DETAIL="install of $m failed"; return 1; }
	done
	out=$(MX_TIMEOUT=180 nca_on m1 init --name again --advertise "$(ip_of m1):7400") || { DETAIL="init after purge failed"; return 1; }
	PEER_ONLY=m1 join_machine m2 worker || return 1
	wait_until 60 "2 active" sh -c "docker exec $(ctr m1) nca --json machines | python3 $HERE/lj.py machines-ready 2" || { DETAIL="m2 not active after joining again"; return 1; }
	DETAIL="purge of all ${#MACHINES[@]} machines left no container, network, nft table, wg device, directory or unit; m1 and m2 installed again: new cluster and a joined worker, 2 active"
}

# stepB: backup, a damaged copy is refused on a fresh machine, the good one restores, the old key is refused,
# other machines join the restored cluster. m4 is the fresh machine (it leaves the old cluster first).
KEY2_FILE=$WORK/api_key2
apps_ids() { nca_on "$1" apps | python3 -c 'import json,sys; print(" ".join(sorted(a["id"] for a in json.load(sys.stdin)["items"])))'; }
stepB() {
	local before sha bad out t0 rc ids old new m restore_ms
	step11 || return 1
	before=$(apps_ids m1)
	sha=$(sha256sum "$WORK/restore-authority.json" | cut -c1-64)
	# a fresh machine: m4 leaves, is purged, installed again
	MX_TIMEOUT=420 mx m4 nca machine leave >>"$LOG" 2>&1 || { DETAIL="m4 could not leave before the restore test"; return 1; }
	MX_TIMEOUT=300 mx m4 nca uninstall --purge >>"$LOG" 2>&1 || { DETAIL="purge of m4 failed"; return 1; }
	mx m4 nca install >>"$LOG" 2>&1 && wait_until 60 "socket on m4" mx m4 test -S /run/nca/nca.sock || { DETAIL="install of m4 failed"; return 1; }
	mkdir -p "$WORK/bad"
	python3 "$HERE/mkbad.py" "$WORK/backup.db" "$WORK/bad" >>"$LOG"
	for f in backup.db restore-authority.json; do docker cp "$WORK/$f" "$(ctr m4):/root/$f" >>"$LOG" 2>&1; done
	for bad in bad-changed.db bad-cut.db bad-extra.db; do
		docker cp "$WORK/bad/$bad" "$(ctr m4):/root/$bad" >>"$LOG" 2>&1
		out=$(mx m4 nca init --name restored --advertise "$(ip_of m4):7400" --restore "/root/$bad" \
			--restore-authority /root/restore-authority.json --restore-authority-sha256 "$sha" 2>&1)
		rc=$?
		log "restore of $bad: rc=$rc: ${out:0:300}"
		[ "$rc" != 0 ] || { DETAIL="a damaged backup ($bad) was restored"; return 1; }
		mx m4 nca --json cluster status >/dev/null 2>&1 && { DETAIL="m4 is initialised after the refused restore of $bad"; return 1; }
		log "m4 nca status after refusing $bad: $(mx m4 nca status 2>&1 | tr '\n' ' ')"
		log "m4 /var/lib/nca after refusing $bad: $(mx m4 sh -c 'ls -A /var/lib/nca | tr "\n" " "')"
	done
	t0=$(now_ms)
	out=$(MX_TIMEOUT=300 mx m4 nca --json init --name restored --advertise "$(ip_of m4):7400" --restore /root/backup.db \
		--restore-authority /root/restore-authority.json --restore-authority-sha256 "$sha" 2>>"$LOG") || { DETAIL="the good backup was refused: $out"; return 1; }
	timing "restore" "$t0"
	restore_ms=$(($(now_ms) - t0))
	new=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { DETAIL="no api_key from the restore"; return 1; }
	(umask 077 && printf '%s\n' "$new" >"$KEY2_FILE")
	old=$(cat "$KEY_FILE")
	# the restored cluster: old declarations, no old machine, pods scheduled again
	ids=$(apps_ids m4)
	[ "$ids" = "$before" ] || { DETAIL="apps after the restore '$ids' differ from before '$before'"; return 1; }
	[ "$(nca_on m4 machines | python3 "$HERE/lj.py" count)" = 1 ] || { DETAIL="the restored cluster lists more than m4"; return 1; }
	wait_until 240 "web ready on the restored cluster" sh -c "docker exec $(ctr m4) nca --json app status web | python3 $HERE/lj.py get ready_pods | grep -qv '^0\$'" ||
		{ DETAIL="web has no ready pod after the restore: $(nca_on m4 app status web | tr -d '\n ')"; return 1; }
	# keys: the old one is refused by the restored cluster, the new one works
	out=$(printf '%s\n%s\n' "$old" "$new" | docker exec -i -e PYTHONPATH=/sdk/src "$(ctr client)" python3 -c '
import sys
from nabedra_container_apps import Cluster
old, new = sys.stdin.read().split()
ep = "https://'"$(ip_of m4)"':7400"
try:
    with Cluster(ep, api_key=old) as c:
        c.status()
    print("OLD-KEY-ACCEPTED")
except Exception as e:
    print("old key refused:", type(e).__name__)
with Cluster(ep, api_key=new) as c:
    s = c.status()
    print("new key works:", s.name, s.machine_count, "machines,", s.app_count, "apps")' 2>>"$LOG")
	log "key check: $out"
	case $out in *OLD-KEY-ACCEPTED*) DETAIL="the old key was accepted by the restored cluster"; return 1 ;; esac
	case $out in *"new key works"*) ;; *) DETAIL="the new key does not work: $out"; return 1 ;; esac
	# a second and a third machine join the restored cluster (wiped first, new join tokens)
	for m in m3 m2; do
		MX_TIMEOUT=300 mx "$m" nca uninstall --purge >>"$LOG" 2>&1 || { DETAIL="purge of $m failed"; return 1; }
		mx "$m" nca install >>"$LOG" 2>&1 && wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { DETAIL="install of $m failed"; return 1; }
	done
	PEER_ONLY=m4 join_machine m3 worker || return 1
	PEER_ONLY=m4 join_machine m2 controller --ingress || return 1
	wait_until 120 "3 machines active in the restored cluster" sh -c "docker exec $(ctr m4) nca --json machines | python3 $HERE/lj.py machines-ready 3" ||
		{ DETAIL="machines did not all become active in the restored cluster"; return 1; }
	sleep 60
	[ "$(nca_on m4 machines | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin)["items"] if m["status"]=="active"))')" = 3 ] || { DETAIL="a joined machine did not stay up"; return 1; }
	wait_until 240 "web x2+ ready" sh -c "docker exec $(ctr m4) nca --json app status web | python3 $HERE/lj.py app-ready 2" ||
		log "web not at its declared count after the restore: $(nca_on m4 app status web | tr -d '\n ')"
	DETAIL="backup restored on fresh m4 in ${restore_ms} ms; changed, cut and extended copies refused (m4 stayed uninitialised); apps [$ids] declared again, web scheduled; old key refused, new key works; m3 and m2 joined and stayed active; web: $(nca_on m4 app status web | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["ready_pods"], "of", d["desired_pods"], "ready")')"
}

# signal_loop: restarts the daemon of m1 when a live test creates $WORK/signals/restart-endpoint.
signal_loop_start() {
	rm -f "$WORK/signals"/*
	(
		while :; do
			if [ -e "$WORK/signals/restart-endpoint" ]; then
				rm -f "$WORK/signals/restart-endpoint"
				log "signal: restarting the daemon of m1 for a live test"
				mx m1 systemctl restart nca >>"$LOG" 2>&1
				until mx m1 nca --json status >/dev/null 2>&1; do sleep 1; done
				touch "$WORK/signals/restarted-endpoint"
			fi
			sleep 0.5
		done
	) >/dev/null 2>&1 &
	echo $! >"$WORK/signals.pid"
	disown $!
}
signal_loop_stop() {
	if [ -f "$WORK/signals.pid" ]; then kill "$(cat "$WORK/signals.pid")" 2>/dev/null || true; fi
	rm -f "$WORK/signals.pid"
}

step_sdk_live() {
	local status others="" m
	for m in m2 m4; do others="$others,https://$(ip_of "$m"):7400"; done
	timing_start=$(now_ms)
	signal_loop_start
	docker exec -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 -e "NCA_ENDPOINT=https://$(ip_of m1):7400" \
		-e "NCA_API_KEY=$(cat "$KEY_FILE")" -e "NCA_OTHER_ENDPOINTS=${others#,}" \
		-e "NCA_ROUTE_HOSTS=$(ip_of m1),$(ip_of m2)" -e "NCA_BAD_SAN_ENDPOINT=https://$(ctr m1):7400" \
		-e "NCA_LIVE_PREFIX=lt" -e "NCA_LIVE_SIGNALS=/signals" \
		-w /sdk "$(ctr client)" timeout 2400 python3 -m unittest ${SDK_LIVE_TESTS:-discover -v -s tests/live -t .} >"$WORK/sdk-live.out" 2>&1
	status=$?
	signal_loop_stop
	timing "sdk-live-tests" "$timing_start"
	DETAIL="$(tail -n 4 "$WORK/sdk-live.out" | tr '\n' ' ')"
	return "$status"
}

# step_sdk_review (--sdk-provision): the SDK live tests on a freshly provisioned cluster.
step_sdk_review() { step_sdk_live; }

stepP4() {
	local pid rss size lines status
	sleep 10
	pid=$(mx m1 systemctl show -p MainPID --value nca)
	# shellcheck disable=SC2016 # awk's $2, not the shell's
	rss=$(mx m1 awk '/^VmRSS/ {print $2}' "/proc/$pid/status")
	size=$(stat -c %s "$NCA_BIN")
	lines=$(NCA_API_KEY="$(cat "$KEY_FILE")" timeout 600 python3 "$HERE/bench.py" "$(ip_of m1):7400" 2>>"$LOG")
	status=$?
	lines=$(printf '%s\nbench: P4 daemon_idle_rss_kib=%s machine=m1\nbench: P4 binary_size_bytes=%s\n' "$lines" "$rss" "$size")
	printf '%s\n' "$lines"
	{
		printf '\n### %s, commit %s\n\n```text\n' "$(date -u +%Y-%m-%dT%H:%MZ)" "$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null)"
		printf '%s\n' "$lines"
		printf '```\n'
	} >>"$ROOT/docs/benchmarks.md"
	DETAIL=$(printf '%s\n' "$lines" | grep 'criterion' | sed 's/^bench: P4 //')
	return "$status"
}

# ── main ───────────────────────────────────────────────────────────────────────────────────

case $MODE in
full | --provision | --preflight | --sdk-provision | --attach) ;;
*)
	printf 'unknown mode %s (use --provision, --preflight, --sdk-provision or --attach)\n' "$MODE" >&2
	exit 2
	;;
esac

if [ "$MODE" != --attach ]; then run_step 0 setup "" step_setup; fi
if [ "$MODE" = --provision ]; then
	run_step 1 init-and-join 0 step1
	exit "$FAILED"
fi

if [ "$MODE" = --preflight ]; then
	run_step pre preflight 0 step_preflight
	exit "$FAILED"
fi

if [ "$MODE" = --sdk-provision ]; then
	run_step pre preflight 0 step_preflight
	run_step 1 init-and-join pre step1
	run_step SDK sdk-review 1 step_sdk_review
	exit "$FAILED"
fi

run_step 1 install-init-join 0 step1
run_step 2 remote-context 1 step2
run_step 3 deploy 1 step3
run_step 4 ingress-route 3 step4
run_step 5 scale-by-redeploy 3 step5
run_step 6 rolling-update-env 3 step6
run_step 6b rolling-update-image 2 step6b
run_step 7 stop-start-restart 3 step7
run_step 8 secret-and-connection 3 step8
run_step 8b secret-rotate 8 step8b
run_step 8c rollback 3 step8c
run_step 9 cron-manual-run 1 step9
run_step L logs 3 stepL
run_step C crons 1 stepC
run_step P pending-pods 3 stepP
run_step CL crash-loop-and-kill 3 stepCL
run_step V volumes 3 stepV
run_step W webhooks 1 stepW
run_step PR prices-and-costs 3 stepPR
run_step U usage 3 stepU
run_step SDK sdk-live-tests 1 step_sdk_live
run_step 10 drain-and-remove 3 step10
run_step 10b purge-and-rejoin 10 step10b
run_step 10e sdk-drain 10b step10e
run_step 10f purge-and-rejoin-again 10e step10f
run_step 10d purge-under-load 10f step10d
run_step 10c machine-leave-worker 10d step10c
run_step 10g machine-leave-controller 10c step10g
run_step 10h machine-leave-leader 10g step10h
run_step R back-to-two-pods 10h stepR
run_step F1 leader-daemon-failover 1 stepF1
run_step F2 leader-machine-loss F1 stepF2
run_step E events 2 stepE
run_step B backup-and-restore "1 2" stepB
run_step Z purge-everything 1 stepZ
if [ "${LIVE_BENCH:-0}" = 1 ]; then run_step P4 bench 1 stepP4; fi
exit "$FAILED"
