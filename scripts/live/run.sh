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
# SDK_LIVE_TESTS (unittest arguments for --sdk-provision, default `discover -s tests -t .`).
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
: >"$LOG"
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"

SLOT=${TLC_SLOT:-$HOME/nca/bin/tlc-slot}
KEY_FILE=$WORK/api_key
CTX_HOME=$WORK/home

cleanup() {
	if [ "$MODE" != --sdk-provision ] && [ "${LIVE_KEEP:-0}" = 1 ]; then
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
	DETAIL="3 machines on $LIVE_SUBNET_PREFIX.0/24, inner Docker up, ${#LIVE_IMAGES[@]} images loaded"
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
    "command": ["sh", "-c", "mkdir -p /www && echo web-\$VER-\$(hostname) > /www/index.html && exec httpd -f -p 8080 -h /www"],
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

# on_m1 FILE_NAME: copies stdin to /tmp/FILE_NAME on m1 (for `-f`).
on_m1() { mx m1 sh -c "cat > /tmp/$1"; }

# deploy_web SCALE VER: `nca app deploy -f` on m1, waiting until the deployment is ready.
deploy_web() {
	web_app "$1" "$2" | on_m1 live-web.json &&
		MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/live-web.json --wait 300s >>"$LOG"
}

app_ready() { nca_on m1 app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
app_stopped() { nca_on m1 app status "$1" | python3 "$HERE/lj.py" app-stopped; }
machines_ready() { nca_on m1 machines | python3 "$HERE/lj.py" machines-ready "$1"; }

# fetch HOST IP [PATH]: GET through the ingress on IP with that Host header.
fetch() { curl -fsS -m 5 -H "Host: $1" "http://$2${3:-/}" 2>>"$LOG"; }
route_has() { fetch "$1" "$2" "${4:-/}" | grep -q -- "$3"; } # HOST IP NEEDLE [PATH]
route_down() { ! fetch "$1" "$2" >/dev/null; }

# hnca ARGS...: the CLI on the host, through the context "live" (TLS, API key).
hnca() { HOME=$CTX_HOME timeout 120 "$NCA_BIN" --context live --json "$@" 2>>"$LOG"; }

# ── steps ─────────────────────────────────────────────────────────────────────────────────

step1() {
	local m out key join
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || { DETAIL="nca install on $m"; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { DETAIL="no /run/nca/nca.sock on $m"; return 1; }
	done
	out=$(MX_TIMEOUT=180 nca_on m1 init --name live --advertise "$(ip_of m1):7400") || { DETAIL="nca init failed"; return 1; }
	key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { DETAIL="no api_key in the init output"; return 1; }
	(umask 077 && printf '%s\n' "$key" >"$KEY_FILE") || { DETAIL="cannot store the API key"; return 1; }
	out=$(nca_on m1 token create --scope join-as-controller --expires-in 15m) || { DETAIL="controller token create failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { DETAIL="no value in the token output"; return 1; }
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on m2 join --peer "$(ip_of m1):7400" --token-stdin --ingress \
		--advertise "$(ip_of m2):7400" >>"$LOG" || { DETAIL="join m2 (controller) failed"; return 1; }
	out=$(nca_on m1 machine invite --role worker --label live=worker) || { DETAIL="machine invite failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { DETAIL="no value in the invite output"; return 1; }
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on m3 join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of m3):7400" >>"$LOG" || { DETAIL="join m3 (worker) failed"; return 1; }
	wait_until 180 "three machines active" machines_ready 3 || { DETAIL="machines did not show 3 active in 180s"; return 1; }
	DETAIL="init m1, joined m2 (controller, ingress) and m3 (worker); 3 active"
}

step2() {
	mkdir -p "$CTX_HOME"
	HOME=$CTX_HOME "$NCA_BIN" context add live --endpoint "$(ip_of m1):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1 ||
		{ DETAIL="context add failed"; return 1; }
	[ "$(stat -c %a "$CTX_HOME/.config/nca/contexts.json")" = 600 ] || { DETAIL="contexts.json is not 0600"; return 1; }
	[ "$(hnca machines | python3 "$HERE/lj.py" count)" = 3 ] || { DETAIL="remote machines did not list 3"; return 1; }
	hnca cluster status >>"$LOG" || { DETAIL="remote cluster status failed"; return 1; }
	DETAIL="host CLI over TLS with the init key: 3 machines, cluster status"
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
	deploy_web 3 1 || { DETAIL="redeploy with scale 3 failed"; return 1; }
	wait_until 120 "web x3" app_ready web 3 || { DETAIL="not 3 ready pods"; return 1; }
	deploy_web 2 1 || { DETAIL="redeploy with scale 2 failed"; return 1; }
	wait_until 120 "web x2" app_ready web 2 || { DETAIL="not back to 2 ready pods"; return 1; }
	DETAIL="web 2 -> 3 -> 2 by redeploying the declaration"
}

step6() {
	deploy_web 2 2 || { DETAIL="rolling update deploy failed"; return 1; }
	wait_until 120 "web ready on VER=2" app_ready web 2 || { DETAIL="not 2 ready pods after the update"; return 1; }
	wait_until 60 "route serves VER=2" route_has web.live.test "$(ip_of m1)" web-2- || { DETAIL="route does not serve the new generation"; return 1; }
	[ "$(nca_on m1 app history web | python3 "$HERE/lj.py" count)" -ge 2 ] || { DETAIL="history has fewer than 2 revisions"; return 1; }
	DETAIL="rolled web to VER=2; route serves it; history recorded"
}

step7() {
	nca_on m1 app stop web >>"$LOG" || { DETAIL="app stop failed"; return 1; }
	wait_until 120 "web stopped" app_stopped web || { DETAIL="web still has running pods"; return 1; }
	wait_until 60 "route down" route_down web.live.test "$(ip_of m1)" || { DETAIL="route still answers while stopped"; return 1; }
	nca_on m1 app start web >>"$LOG" || { DETAIL="app start failed"; return 1; }
	wait_until 180 "web started" app_ready web 2 || { DETAIL="web not ready again after start"; return 1; }
	wait_until 60 "route back" route_has web.live.test "$(ip_of m1)" web-2- || { DETAIL="route not back after start"; return 1; }
	DETAIL="stop: no pods, route down; start: 2 ready, route back"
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
	wait_until 90 "client reaches web" route_has client.live.test "$(ip_of m1)" web-2- /peer ||
		{ DETAIL="client -> web.internal refused despite the Connection"; return 1; }
	[ "$(nca_on m1 connection list | python3 "$HERE/lj.py" count)" = 1 ] || { DETAIL="connection list is not 1"; return 1; }
	DETAIL="secret reached the pod (not in reads); client -> web refused, then allowed by a Connection"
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

step10() {
	local id
	id=$(nca_on m1 machines | python3 "$HERE/lj.py" machine-id "$(ip_of m3):7400") || { DETAIL="m3 not in machines"; return 1; }
	MX_TIMEOUT=420 nca_on m1 machine drain "$id" --timeout 6m >>"$LOG" || { DETAIL="drain of m3 ($id) failed"; return 1; }
	nca_on m1 app pods web | python3 "$HERE/lj.py" not-on "$id" || { DETAIL="web pods still on m3 after the drain"; return 1; }
	wait_until 180 "web ready off m3" app_ready web 2 || { DETAIL="web not 2 ready after the drain"; return 1; }
	nca_on m1 machine remove "$id" >>"$LOG" || { DETAIL="machine remove failed"; return 1; }
	machines_two() { [ "$(nca_on m1 machines | python3 "$HERE/lj.py" count)" = 2 ]; }
	wait_until 120 "m3 gone" machines_two || { DETAIL="machines still lists m3"; return 1; }
	DETAIL="m3 ($id) drained (web moved, still 2 ready) and removed; 2 machines"
}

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

step_sdk_review() {
	local status
	local -a cases
	read -r -a cases <<<"${SDK_LIVE_TESTS:-discover -s tests -t .}"
	(cd "$ROOT/sdk/python" &&
		NCA_ENDPOINT="https://$(ip_of m1):7400" NCA_API_KEY="$(cat "$KEY_FILE")" \
			NCA_ROUTE_HOSTS="$(ip_of m1),$(ip_of m2)" NCA_REVIEW_PREFIX="$LIVE_PREFIX" \
			SDK_REVIEW_REPORT="$WORK/evidence.jsonl" env -u PYTHONPATH \
			timeout 1500 "${SDK_PYTHON:-python3}" -m unittest -v "${cases[@]}"
	) >>"$LOG" 2>&1
	status=$?
	DETAIL="installed SDK live tests: ${cases[*]} (see redacted log)"
	return "$status"
}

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
full | --provision | --preflight | --sdk-provision) ;;
*)
	printf 'unknown mode %s (use --provision, --preflight or --sdk-provision)\n' "$MODE" >&2
	exit 2
	;;
esac

run_step 0 setup "" step_setup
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
run_step 6 rolling-update 3 step6
run_step 7 stop-start 3 step7
run_step 8 secret-and-connection 3 step8
run_step 9 cron-manual-run 1 step9
run_step 10 drain-and-remove 3 step10
run_step 11 backup "1 2" step11
run_step P4 bench 1 stepP4
exit "$FAILED"
