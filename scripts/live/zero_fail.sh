#!/usr/bin/env bash
# Zero failed requests on the merged build (decision 50; the proxy and resolver of decision 71). Four machines:
# m1 (`nca init`, ingress), m2 and m3 (controllers, ingress), m4 (worker). Four apps are routed through every
# ingress machine and a request stream (a new connection per request, about 10 per second per ingress machine and
# app, 3 s time-out) runs through all of them without a break while the scenarios below are applied one after the
# other. Every scenario is a time window; each request belongs to the window it started in. One verdict line per
# scenario and ingress machine:
#
#   PASS ZERO <scenario> <ingress> N requests, 0 failed, S slower than 1 s
#   FAIL ZERO <scenario> <ingress> N requests, F failed, S slower than 1 s
#
# Apps: web (busybox, 3 pods), site and shop (nginx, 2 pods each), solo (nginx, ONE pod).
# Scenarios, in order:
#   steady60         60 s with no change
#   roll1..roll6     six rolling image updates: site stable->mainline, shop, solo, then each back again; the
#                    Caddy log of every ingress machine is read before the first and after the last: no
#                    "servers shutting down" line and no new "load complete" means the proxy was never reloaded
#   up1 down1 up2 down2 up3 down3   web 3->5->3->6->2->4->3
#   restart          apps.restart of site
#   stopstart        apps.stop and apps.start of shop (requests to shop itself are left out between the stop and
#                    its return to ready: it is stopped; the other three apps are counted)
#   worker-stop30    the worker's daemon stopped for 30 s, then started
#   leader-kill      the leader's daemon killed with SIGKILL (systemd starts it again), 45 s of observation
#   drain            the worker m4 drained (it stays "draining" until removed: machines_up counts it)
#   restart-<m>      the daemon of each machine restarted in turn (systemctl restart nca)
#   observe300       300 s with no change after the last restart (the 20 s loss of pod traffic seen once, about
#                    180 s after rolling restarts, would show here: `wg show all latest-handshakes` of every
#                    machine is recorded every 20 s in handshakes.log for the whole run)
#
#   scripts/live/zero_fail.sh            start the machines and run everything
#   scripts/live/zero_fail.sh --attach   run on the machines of an earlier LIVE_KEEP=1 run
#   ZERO_ONLY="roll1 up1" ...            only those scenarios (the apps must exist: --attach)
#
# Environment: NCA_BIN (prebuilt release binary), LIVE_KEEP=1, LIVE_PREFIX (nca-z1), LIVE_SUBNET_PREFIX
# (172.31.236), LIVE_CPUS (2), LIVE_MEMORY (2g), OBSERVE_SECONDS (300).
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
LIVE_PREFIX=${LIVE_PREFIX:-nca-z1}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236}
LIVE_MEMORY=${LIVE_MEMORY:-2g}
WORK=${WORK:-$ROOT/target/live/zero}
LOG=$WORK/zero.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
OBSERVE_SECONDS=${OBSERVE_SECONDS:-300}
mkdir -p "$WORK"
if [ "$MODE" != --attach ]; then : >"$LOG"; fi
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
MACHINES=(m1 m2 m3 m4)
CONTROLLERS="m1 m2 m3"
INGRESS="m1 m2 m3"
MIB=1048576
KEY_FILE=$WORK/api_key
HOSTS=web.z1.test,site.z1.test,shop.z1.test,solo.z1.test

ZERO_FAIL=0
cleanup() {
	jobs -p | xargs -r kill 2>/dev/null
	stream_end
	if [ -f "$WORK/hs.pid" ]; then kill "$(cat "$WORK/hs.pid")" 2>/dev/null; fi
	if [ "$MODE" = --attach ] || [ "${LIVE_KEEP:-0}" = 1 ]; then log "machines left running"; else teardown; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

pass() { printf 'PASS %s %s\n' "$1" "$2"; log "PASS $1 $2"; }
fail() { printf 'FAIL %s %s\n' "$1" "$2"; log "FAIL $1 $2"; ZERO_FAIL=$((ZERO_FAIL + 1)); }
note() { printf 'NOTE %s %s\n' "$1" "$2"; log "NOTE $1 $2"; }

nca_q() {
	local m
	for m in $CONTROLLERS; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1 </dev/null; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
app_stopped() { nca_q app status "$1" | python3 "$HERE/lj.py" app-stopped; }
# machines_up N: N machines are joined and reachable (active or draining; a drained machine stays draining).
machines_up() { nca_q machines | python3 "$HERE/lj.py" machines-up "$1"; }
voters_are() { [ "$(nca_q cluster status | python3 "$HERE/lj.py" len voter_ids)" = "$1" ]; }
machine_id_of() { nca_q machines | python3 "$HERE/lj.py" machine-id "$(ip_of "$1"):7400"; }
gen_of() { nca_q app status "$1" | python3 "$HERE/lj.py" get generation; }
on_m1() { mx m1 sh -c "cat > /tmp/$1"; }
leader_machine() {
	local id m
	id=$(nca_q cluster status | python3 "$HERE/lj.py" get leader_id) || return 1
	for m in "${MACHINES[@]}"; do [ "$(machine_id_of "$m")" = "$id" ] && { echo "$m"; return 0; }; done
	return 1
}

# ── apps ────────────────────────────────────────────────────────────────────────────────────

busy_app() { # ID SCALE VER
	cat <<EOF
{"id": "$1", "pod_spec": {"image": "busybox:stable", "port": 8080, "cpu": 0.05, "memory": $((32 * MIB)),
 "env": {"VER": "$3"}, "command": ["sh", "-c", "mkdir -p /www && echo $1-\$(hostname) > /www/index.html && exec httpd -f -p 8080 -h /www"],
 "health": "/"}, "scale": $2, "routes": [{"domain": "$1.z1.test", "path": "/", "https": false}],
 "volumes": {}, "labels": {}, "handlers": []}
EOF
}
nginx_app() { # ID IMAGE SCALE
	cat <<EOF
{"id": "$1", "pod_spec": {"image": "$2", "port": 80, "cpu": 0.05, "memory": $((48 * MIB)),
 "env": {}, "command": null, "health": "/"}, "scale": $3,
 "routes": [{"domain": "$1.z1.test", "path": "/", "https": false}],
 "volumes": {}, "labels": {}, "handlers": []}
EOF
}
deploy_json() { # NAME: JSON on stdin; waits for the rollout
	cat | on_m1 "z1-$1.json" && MX_TIMEOUT=420 nca_on m1 app deploy -f "/tmp/z1-$1.json" --wait 360s >>"$LOG" 2>&1
}

# ── setup ───────────────────────────────────────────────────────────────────────────────────

join_m() { # M ROLE [FLAGS]
	local m=$1 role=$2 out tok
	shift 2
	out=$(nca_on m1 machine invite --role "$role") || return 1
	tok=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$tok" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG"
}

setup_machines() {
	local m out
	[ -x "$NCA_BIN" ] || { log "NCA_BIN=$NCA_BIN is not executable"; return 1; }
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
	out=$(MX_TIMEOUT=180 nca_on m1 init --name z1 --advertise "$(ip_of m1):7400") || return 1
	(umask 077 && printf '%s' "$out" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE") || return 1
	join_m m2 controller --ingress || return 1
	join_m m3 controller --ingress || return 1
	join_m m4 worker || return 1
	wait_until 180 "4 machines up" machines_up 4 || return 1
	wait_until 120 "three voters" voters_are 3 || return 1
	return 0
}

start_apps() {
	busy_app web 3 1 | deploy_json web || { fail ZERO "web did not deploy"; return 1; }
	nginx_app site nginx:stable-alpine 2 | deploy_json site || { fail ZERO "site did not deploy"; return 1; }
	nginx_app shop nginx:stable-alpine 2 | deploy_json shop || { fail ZERO "shop did not deploy"; return 1; }
	nginx_app solo nginx:stable-alpine 1 | deploy_json solo || { fail ZERO "solo did not deploy"; return 1; }
	local a
	for a in "web 3" "site 2" "shop 2" "solo 1"; do
		# shellcheck disable=SC2086
		set -- $a
		wait_until 120 "$1 ready" app_ready "$1" "$2" || { fail ZERO "$1 is not ready with $2 pods"; return 1; }
	done
	# every route answers on every ingress machine
	local h m
	for h in web site shop solo; do
		for m in $INGRESS; do
			wait_until 60 "$h via $m" curl -fsS -m 3 -o /dev/null -H "Host: $h.z1.test" "http://$(ip_of "$m")/" ||
				{ fail ZERO "$h.z1.test does not answer through $m"; return 1; }
		done
	done
	return 0
}

# ── stream and windows ──────────────────────────────────────────────────────────────────────

stream_begin() {
	local ips
	ips=$(for m in $INGRESS; do echo "$(ip_of "$m")"; done | paste -sd,)
	rm -f "$WORK/flow.log" "$WORK/flow.log.stop"
	FLOW_PERIOD=0.1 python3 "$HERE/request_stream.py" "$WORK/flow.log" "$ips" "$HOSTS" 3 >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/stream.pid"
	disown $!
}
stream_end() {
	touch "$WORK/flow.log.stop"
	if [ -f "$WORK/stream.pid" ]; then
		for _ in $(seq 1 100); do kill -0 "$(cat "$WORK/stream.pid")" 2>/dev/null || break; sleep 0.2; done
		rm -f "$WORK/stream.pid"
	fi
}
# scen_begin NAME [EXCLUDED_HOST]; scen_end
scen_begin() {
	SCEN=$1
	SCEN_EXCL=${2:--}
	SCEN_T0=$(now_ms)
	log "=== scenario $SCEN"
	printf 'SCENARIO %s\n' "$SCEN"
}
scen_end() { printf '%s\t%s\t%s\t%s\n' "$SCEN" "$SCEN_T0" "$(now_ms)" "$SCEN_EXCL" >>"$WORK/scen.tsv"; }
want() { [ -z "${ZERO_ONLY:-}" ] || case " $ZERO_ONLY " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

caddy_counts() { # M: "<changed configurations> <servers shutting down>" in the proxy's log since it started. The daemon
	# posts its configuration to Caddy's /load every few seconds and at every change of pods; Caddy answers "config is
	# unchanged" to all but a real change, which is the only one that logs "servers shutting down" (a reload).
	local log loads unchanged
	log=$(mx "$1" docker logs nca-caddy 2>&1 </dev/null)
	loads=$(printf '%s\n' "$log" | grep -c 'load complete')
	unchanged=$(printf '%s\n' "$log" | grep -c 'config is unchanged')
	printf '%s %s' "$((loads - unchanged))" "$(printf '%s\n' "$log" | grep -c 'servers shutting down')"
}
caddy_snapshot() { local m; for m in $INGRESS; do echo "$m $(caddy_counts "$m")"; done >"$1"; }

handshake_sampler() {
	(
		while :; do
			for m in "${MACHINES[@]}"; do
				machine_running "$m" || continue
				mx "$m" wg show all latest-handshakes 2>/dev/null </dev/null | sed "s/^/$(date +%s) $m /"
			done >>"$WORK/handshakes.log"
			sleep 20
		done
	) >/dev/null 2>&1 &
	echo $! >"$WORK/hs.pid"
	disown $!
}

# ── scenarios ───────────────────────────────────────────────────────────────────────────────

tail_wait() { sleep "${1:-8}"; }

do_roll() { # NAME APP IMAGE SCALE
	want "$1" || return 0
	scen_begin "$1"
	nginx_app "$2" "$3" "$4" | deploy_json "$2" || log "deploy of $2 ($3) returned non-zero"
	wait_until 120 "$2 ready" app_ready "$2" "$4"
	tail_wait 8
	scen_end
}
do_scale() { # NAME N
	want "$1" || return 0
	scen_begin "$1"
	busy_app web "$2" 1 | deploy_json web || log "deploy of web x$2 returned non-zero"
	wait_until 180 "web ready x$2" app_ready web "$2"
	tail_wait 8
	scen_end
}

sc_restart() {
	want restart || return 0
	local g0
	g0=$(gen_of site)
	scen_begin restart
	nca_on m1 app restart site >>"$LOG" 2>&1
	gen_advanced() { [ "$(gen_of site)" -gt "$g0" ]; }
	wait_until 60 "site generation advanced" gen_advanced || log "restart did not advance the generation of site"
	wait_until 180 "site ready after the restart" app_ready site 2
	tail_wait 8
	scen_end
}
sc_stopstart() {
	want stopstart || return 0
	scen_begin stopstart shop.z1.test
	nca_on m1 app stop shop >>"$LOG" 2>&1
	wait_until 120 "shop stopped" app_stopped shop
	sleep 10
	nca_on m1 app start shop >>"$LOG" 2>&1
	wait_until 180 "shop ready after the start" app_ready shop 2
	sleep 4
	scen_end
	# a few seconds of the route coming back belong to the next window
	tail_wait 8
}
sc_worker_stop() {
	want worker-stop30 || return 0
	scen_begin worker-stop30
	mx m4 nca stop >>"$LOG" 2>&1 </dev/null
	sleep 30
	mx m4 nca start >>"$LOG" 2>&1 </dev/null
	wait_until 120 "m4 up again" machines_up 4
	sleep 30
	scen_end
}
sc_leader_kill() {
	want leader-kill || return 0
	local l
	l=$(leader_machine) || { fail ZERO "leader-kill: no leader"; return 0; }
	log "leader is $l"
	scen_begin leader-kill
	mx "$l" systemctl kill -s SIGKILL nca >>"$LOG" 2>&1 </dev/null
	sleep 45
	wait_until 120 "4 machines up" machines_up 4
	scen_end
	LEADER_KILLED=$l
}
sc_drain() {
	want drain || return 0
	local id
	id=$(machine_id_of m4) || { fail ZERO "drain: m4 has no id"; return 0; }
	scen_begin drain
	MX_TIMEOUT=600 nca_on m1 machine drain "$id" --timeout 9m >"$WORK/drain.out" 2>&1 || log "drain returned non-zero: $(head -c 300 "$WORK/drain.out")"
	sleep 8
	scen_end
}
sc_restart_all() {
	local m order
	# the drained worker first, then the controllers with the leader last
	order="m4 $(for m in m1 m2 m3; do [ "$m" = "$(leader_machine)" ] || echo "$m"; done | paste -sd' ') $(leader_machine)"
	log "daemon restart order: $order"
	for m in $order; do
		want "restart-$m" || continue
		scen_begin "restart-$m"
		mx "$m" systemctl restart nca >>"$LOG" 2>&1 </dev/null
		wait_until 120 "$m answers" mx "$m" nca --json status
		wait_until 120 "4 machines up" machines_up 4
		sleep 25
		scen_end
	done
}
sc_observe() {
	want observe300 || return 0
	scen_begin observe300
	sleep "$OBSERVE_SECONDS"
	scen_end
}

# ── report ──────────────────────────────────────────────────────────────────────────────────

report() {
	python3 "$HERE/zero_fail_report.py" "$WORK/flow.log" "$WORK/scen.tsv" "$LIVE_SUBNET_PREFIX" >"$WORK/report.txt" 2>>"$LOG"
	cat "$WORK/report.txt"
	local bad
	bad=$(grep -c '^FAIL' "$WORK/report.txt")
	ZERO_FAIL=$((ZERO_FAIL + bad))
}

main() {
	local t_start m
	t_start=$(date +%s)
	if [ "$MODE" = --attach ]; then
		[ -s "$KEY_FILE" ] || { echo "no $KEY_FILE: --attach needs the work directory of the run that started the machines" >&2; exit 2; }
	else
		setup_machines || { fail SETUP "the machines could not be started and enrolled"; echo "DONE $ZERO_FAIL failed"; return 1; }
	fi
	# (re)deploy the four apps in their starting state: after --attach this undoes what an earlier run left
	start_apps || { echo "DONE $ZERO_FAIL failed"; return 1; }
	: >"$WORK/scen.tsv"
	handshake_sampler
	caddy_snapshot "$WORK/caddy.before"
	stream_begin
	sleep 5
	if want steady60; then scen_begin steady60; sleep 60; scen_end; fi
	caddy_snapshot "$WORK/caddy.rolls.before"
	do_roll roll1 site nginx:mainline-alpine 2
	do_roll roll2 shop nginx:mainline-alpine 2
	do_roll roll3 solo nginx:mainline-alpine 1
	do_roll roll4 site nginx:stable-alpine 2
	do_roll roll5 shop nginx:stable-alpine 2
	do_roll roll6 solo nginx:stable-alpine 1
	caddy_snapshot "$WORK/caddy.rolls.after"
	do_scale up1 5
	do_scale down1 3
	do_scale up2 6
	do_scale down2 2
	do_scale up3 4
	do_scale down3 3
	sc_restart
	sc_stopstart
	sc_worker_stop
	sc_leader_kill
	sc_drain
	sc_restart_all
	sc_observe
	stream_end
	caddy_snapshot "$WORK/caddy.after"
	for m in "${MACHINES[@]}"; do
		mx "$m" journalctl -u nca -o short-unix --no-pager >"$WORK/journal-$m.log" 2>/dev/null </dev/null
		mx "$m" docker logs nca-caddy >"$WORK/caddy-$m.log" 2>&1 </dev/null
	done
	report
	# the proxy is never reloaded by a rolling update
	local b a
	for m in $INGRESS; do
		b=$(awk -v m="$m" '$1 == m' "$WORK/caddy.rolls.before")
		a=$(awk -v m="$m" '$1 == m' "$WORK/caddy.rolls.after")
		if [ -n "$b" ] && [ "$b" = "$a" ]; then
			pass ZERO "proxy not reloaded by the six rolling updates on $m: (changed configurations, 'servers shutting down') ${b#* } before and after"
		else
			fail ZERO "proxy log of $m changed during the six rolling updates: before '${b#* }' after '${a#* }'"
		fi
	done
	echo "DONE $ZERO_FAIL failed, $((($(date +%s) - t_start) / 60)) min, log $LOG"
	return "$ZERO_FAIL"
}
main
