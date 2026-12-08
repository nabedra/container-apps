#!/usr/bin/env bash
# The live check (plans/1.0.0.md, Tests, "Live check"): three privileged Debian containers on the
# local Docker, each with systemd, its own Docker Engine and `nca daemon`, on a user-defined
# network with fixed addresses. One pass, one line per step:
#
#   STEP <n> <name>: PASS|FAIL <detail>
#
# Exit status is the number of failed steps (0: all passed). A step whose prerequisite failed is
# reported FAIL without running; independent steps still run. Diagnostics: target/live/live.log.
#
#   scripts/live/run.sh               build nca (unless NCA_BIN is set) and run steps 1-9 and P4
#   scripts/live/run.sh --provision   build, start and enroll the three machines only
#   scripts/live/run.sh --con006              only setup, join and the 100-round blueprint CLI check
#   scripts/live/run.sh --con006-preflight    preflight under the isolated CON-006 names
#   scripts/live/run.sh --sdk-provision       isolate the SDK review cluster and run its driver
#   scripts/live/run.sh --preflight   only the machines: inner Docker runs busybox, WireGuard between
#                                     machines, nft inet family, br_netfilter; then tear down
#
# Environment: NCA_BIN (prebuilt binary), LIVE_KEEP=1 (leave the machines up), CADDY_IMAGE,
# LIVE_SUBNET_PREFIX (default 172.31.250), LIVE_CPUS (2), LIVE_MEMORY (3g), HOOK_PORT (18089).
# Quiet machine: each machine gets --cpus and --memory; images are built and loaded one at a time.
# Step functions and helpers are called through run_step and wait_until.
# shellcheck disable=SC2317
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
WORK=$ROOT/target/live
if [ "$MODE" = --con006 ] || [ "$MODE" = --con006-preflight ]; then
	WORK=$WORK/con006
	LIVE_PREFIX=${LIVE_PREFIX:-nca-con006}
	LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251}
fi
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

HOOK_PORT=${HOOK_PORT:-18089}
HOOK_PID=""
SLOT=${TLC_SLOT:-$HOME/nca/bin/tlc-slot}

cleanup() {
	[ -n "$HOOK_PID" ] && kill "$HOOK_PID" 2>/dev/null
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
	local pinned
	teardown
	if [ "$MODE" != --preflight ] && [ "$MODE" != --con006-preflight ]; then
		build_nca || { DETAIL="cargo build --release failed"; return 1; }
		if [ "$MODE" = --con006 ]; then
			pinned=$(mktemp "$WORK/nca.XXXXXX") || { DETAIL="cannot reserve pinned nca path"; return 1; }
			install -m 0555 "$NCA_BIN" "$pinned" || { DETAIL="cannot pin nca binary"; return 1; }
			NCA_BIN=$pinned
		fi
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

# ── blueprints ──────────────────────────────────────────────────────────────────────────────

# blueprint WEB_IMAGE SEED_GEN WITH_BATCH(0|1)
blueprint() {
	local batch="" hooks=""
	if [ "$3" = 1 ]; then
		batch=$(
			cat <<EOF
,
    {
      "name": "batch",
      "secrets": {"LIVE_SECRET": "live-secret"},
      "pods": [{"name": "env", "image": "busybox:stable", "replicas": 1,
                "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]}],
      "jobs": [{"name": "tock", "image": "busybox:stable", "command": ["sh", "-c", "echo tock"]}],
      "crons": [{"name": "tick", "schedule": "* * * * *", "job": "tock", "concurrency": "forbid"}]
    }
EOF
		)
		hooks=$(
			cat <<EOF
,
  "webhooks": [{"name": "live", "url": "http://$GATEWAY:$HOOK_PORT/hook",
                "events": ["job.started", "job.completed", "pod.ready"],
                "secret": {"secret": "hook-secret"}}]
EOF
		)
	fi
	cat <<EOF
{
  "apps": [
    {
      "name": "web",
      "placement": {"strategy": "spread", "distinct_machines": true},
      "pods": [{
        "name": "nginx", "image": "$1", "replicas": 2, "ports": [80],
        "resources": {"cpu": 0.1, "memory": "64Mi"},
        "readiness": {"type": "http", "path": "/", "port": 80, "interval": "2s", "timeout": "1s", "retries": 2}
      }],
      "routes": [{"name": "web", "domain": "web.live.test", "target": "nginx:80", "https": false}]
    },
    {
      "name": "olap",
      "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "100Mi"}],
      "pods": [
        {
          "name": "seed", "image": "busybox:stable", "replicas": 1, "ports": [8080],
          "env": {"GEN": "$2"},
          "command": ["sh", "-c", "echo boot-\$GEN >> /data/boots; exec httpd -f -p 8080 -h /data"],
          "mounts": [{"volume": "data", "path": "/data"}],
          "placement": {"selector": {"labels": {"ingress": "true"}}},
          "readiness": {"type": "tcp", "port": 8080, "interval": "2s", "timeout": "1s", "retries": 2}
        },
        {
          "name": "worker", "image": "busybox:stable", "replicas": 2,
          "placement": {"strategy": "spread"},
          "depends_on": ["seed"],
          "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"],
          "lifecycle": {
            "on_drain": ["sh", "-c", "wget -q -O /dev/null http://$GATEWAY:$HOOK_PORT/drain?from=\$HOSTNAME || true"],
            "grace_period": "10s", "drain_timeout": "20s"
          }
        }
      ]
    }$batch
  ],
  "connections": [{"source": "web", "target": "olap/seed", "ports": [8080], "protocol": "tcp"}]$hooks
}
EOF
}

apply_blueprint() { # WEB_IMAGE SEED_GEN WITH_BATCH
	blueprint "$@" >"$WORK/blueprint.json"
	mx m1 sh -c 'cat > /tmp/live-blueprint.json' <"$WORK/blueprint.json" &&
		nca_on m1 blueprint apply /tmp/live-blueprint.json >>"$LOG"
}

route_ok() { # IP
	curl -fsS -m 5 -H 'Host: web.live.test' "http://$1/" 2>>"$LOG" | grep -qi nginx
}

machines_ready() { nca_on m1 machines list | python3 "$HERE/lj.py" machines-ready "$1"; }

# ── steps ─────────────────────────────────────────────────────────────────────────────────

ADMIN_TOKEN=""

step1() {
	local m out join
	local -a m2_cell=() m3_cell=()
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || { DETAIL="nca install on $m"; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { DETAIL="no /run/nca/nca.sock on $m"; return 1; }
	done
	out=$(nca_on m1 init --name live --advertise "$(ip_of m1):7400") || { DETAIL="nca init failed"; return 1; }
	ADMIN_TOKEN=$(printf '%s' "$out" | python3 "$HERE/lj.py" get admin_token) || { DETAIL="no admin_token in init output"; return 1; }
	if [ "$MODE" = --sdk-provision ]; then
		nca_on m1 cell create review-outside >>"$LOG" || { DETAIL="create SDK outside cell"; return 1; }
		nca_on m1 cell create review-drain >>"$LOG" || { DETAIL="create SDK drain cell"; return 1; }
		m2_cell=(--cell review-outside)
		m3_cell=(--cell review-drain)
	fi
	out=$(nca_on m1 token create --scope join-control-plane --ttl 15m --max-uses 2) || { DETAIL="token create failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get token secret value join_token) || { DETAIL="no token in token create output"; return 1; }
	printf '%s' "$join" | nca_on m2 join --peer "$(ip_of m1):7400" --token-stdin --ingress \
		--advertise "$(ip_of m2):7400" "${m2_cell[@]}" >>"$LOG" || { DETAIL="join m2 failed"; return 1; }
	printf '%s' "$join" | nca_on m3 join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of m3):7400" "${m3_cell[@]}" >>"$LOG" || { DETAIL="join m3 failed"; return 1; }
	wait_until 180 "three machines ready" machines_ready 3 || { DETAIL="machines list did not show 3 ready in 180s"; return 1; }
	DETAIL="init m1, joined m2 (ingress) and m3; 3 ready"
}

step2() {
	apply_blueprint nginx:stable-alpine 1 0 || { DETAIL="blueprint apply failed"; return 1; }
	wait_until 240 "web/nginx x2" pod_count_is web nginx 2 || { DETAIL="web/nginx not 2 running in 240s"; return 1; }
	wait_until 240 "olap/seed x1" pod_count_is olap seed 1 || { DETAIL="olap/seed not running in 240s"; return 1; }
	wait_until 240 "olap/worker x2" pod_count_is olap worker 2 || { DETAIL="olap/worker not 2 running in 240s"; return 1; }
	local machines seed_start worker_start
	machines=$(pod_containers web nginx | awk '{print $1}' | sort -u | wc -l)
	[ "$machines" -eq 2 ] || { DETAIL="web/nginx replicas share a machine (spread, distinct)"; return 1; }
	# depends_on: no worker started before the seed.
	seed_start=$(pod_exec olap seed 0 sh -c 'stat -c %Y /proc/1') || { DETAIL="cannot exec in seed"; return 1; }
	worker_start=$(pod_exec olap worker 0 sh -c 'stat -c %Y /proc/1') || true
	if [ -n "$seed_start" ] && [ -n "$worker_start" ] && [ "$worker_start" -lt "$seed_start" ]; then
		DETAIL="worker-0 started before seed-0 (depends_on)"
		return 1
	fi
	DETAIL="web 2 replicas on 2 machines; olap seed 1 + workers 2, workers after seed"
}

step3() {
	local wm sm w n
	sm=$(machine_of olap seed 0)
	w=""
	for n in 0 1; do
		wm=$(machine_of olap worker "$n")
		if [ -n "$wm" ] && [ "$wm" != "$sm" ]; then w=$n; break; fi
	done
	[ -n "$w" ] || { DETAIL="no worker on a machine other than the seed's ($sm)"; return 1; }
	wait_until 60 "worker-$w reaches seed by DNS" \
		pod_exec olap worker "$w" wget -q -T 5 -O - http://seed.olap.internal:8080/boots ||
		{ DETAIL="worker-$w ($wm) cannot fetch seed.olap.internal:8080 on $sm"; return 1; }
	wait_until 60 "web reaches olap/seed through the Connection" \
		pod_exec web nginx 0 wget -q -T 5 -O - http://seed.olap.internal:8080/boots ||
		{ DETAIL="web -> olap/seed refused despite the Connection"; return 1; }
	pod_exec olap worker "$w" nslookup nginx.web.internal >>"$LOG" 2>&1 ||
		{ DETAIL="nginx.web.internal does not resolve"; return 1; }
	if pod_exec olap worker "$w" wget -q -T 5 -O - http://nginx.web.internal/ >>"$LOG" 2>&1; then
		DETAIL="olap -> web connected without a Connection (G13)"
		return 1
	fi
	DETAIL="worker-$w on $wm -> seed on $sm by DNS; web -> olap/seed allowed; olap -> web refused"
}

step4() {
	local m bad=""
	for m in m1 m2; do
		wait_until 90 "route via $m" route_ok "$(ip_of "$m")" || bad="$bad $m"
	done
	[ -z "$bad" ] || { DETAIL="route web.live.test does not answer via:$bad"; return 1; }
	DETAIL="web.live.test answers via m1 and m2"
}

hook_has() { grep -q "$1" "$WORK/hook.log" 2>/dev/null; }

step5() {
	nca_on m1 pod scale web/nginx --replicas 3 >>"$LOG" || { DETAIL="scale up failed"; return 1; }
	wait_until 180 "web/nginx x3" pod_count_is web nginx 3 || { DETAIL="not 3 replicas in 180s"; return 1; }
	nca_on m1 pod scale web/nginx --replicas 2 >>"$LOG" || { DETAIL="scale down failed"; return 1; }
	wait_until 180 "web/nginx x2" pod_count_is web nginx 2 || { DETAIL="not back to 2 in 180s"; return 1; }
	nca_on m1 pod scale olap/worker --replicas 1 >>"$LOG" || { DETAIL="worker scale down failed"; return 1; }
	wait_until 180 "olap/worker x1" pod_count_is olap worker 1 || { DETAIL="worker not 1 in 180s"; return 1; }
	wait_until 30 "drain hook called" hook_has '^drain ' || { DETAIL="worker drain hook did not run"; return 1; }
	nca_on m1 pod scale olap/worker --replicas 2 >>"$LOG" || { DETAIL="worker scale up failed"; return 1; }
	wait_until 180 "olap/worker x2" pod_count_is olap worker 2 || { DETAIL="worker not 2 in 180s"; return 1; }
	apply_blueprint nginx:mainline-alpine 1 0 || { DETAIL="rolling update apply failed"; return 1; }
	wait_until 300 "web on nginx:mainline-alpine" pod_count_is web nginx 2 nginx:mainline-alpine ||
		{ DETAIL="rolling update did not finish in 300s"; return 1; }
	wait_until 60 "route after update" route_ok "$(ip_of m1)" || { DETAIL="route down after update"; return 1; }
	DETAIL="web 2->3->2, worker 2->1 (drain hook ran)->2, rolled to nginx:mainline-alpine"
}

seed_id() { pod_containers olap seed | awk '{print $2}'; }

step6() {
	local before after boots
	before=$(seed_id)
	[ -n "$before" ] || { DETAIL="no seed container"; return 1; }
	pod_exec olap seed 0 sh -c 'echo keep-me > /data/marker' || { DETAIL="cannot write the volume"; return 1; }
	apply_blueprint nginx:mainline-alpine 2 0 || { DETAIL="apply (seed GEN=2) failed"; return 1; }
	seed_replaced() { local id; id=$(seed_id); [ -n "$id" ] && [ "$id" != "$before" ]; }
	wait_until 240 "seed replaced" seed_replaced || { DETAIL="seed instance not replaced in 240s"; return 1; }
	after=$(seed_id)
	[ "$(pod_exec olap seed 0 cat /data/marker)" = keep-me ] || { DETAIL="marker lost on replacement (G14)"; return 1; }
	boots=$(pod_exec olap seed 0 cat /data/boots | tr '\n' ' ')
	DETAIL="seed $before -> $after kept /data (boots: ${boots% })"
}

step7() {
	docker kill "$(ctr m3)" >>"$LOG" 2>&1 || { DETAIL="docker kill m3 failed"; return 1; }
	route_ok "$(ip_of m1)" || route_ok "$(ip_of m2)" || log "route briefly down right after the kill"
	# A failure while m3 is down still restarts it, so later steps run against three machines.
	restart_m3_and_fail() {
		docker start "$(ctr m3)" >>"$LOG" 2>&1
		wait_until 180 "inner docker on m3 (after a failed check)" inner_docker_up m3
		wait_until 300 "m3 rejoined (after a failed check)" machines_ready 3
		return 1
	}
	wait_until 300 "web x2 on m1+m2" pod_count_is web nginx 2 || { DETAIL="web not rescheduled off m3 in 300s"; restart_m3_and_fail; return 1; }
	wait_until 300 "worker x2 on m1+m2" pod_count_is olap worker 2 || { DETAIL="workers not rescheduled off m3 in 300s"; restart_m3_and_fail; return 1; }
	{ route_ok "$(ip_of m1)" && route_ok "$(ip_of m2)"; } || { DETAIL="route not answering with m3 down"; restart_m3_and_fail; return 1; }
	docker start "$(ctr m3)" >>"$LOG" 2>&1 || { DETAIL="docker start m3 failed"; return 1; }
	wait_until 180 "inner docker on m3" inner_docker_up m3 || { DETAIL="m3 inner Docker not back"; return 1; }
	wait_until 300 "m3 rejoined" machines_ready 3 || { DETAIL="m3 not ready again in 300s"; return 1; }
	no_stale_on_m3() { [ "$(mx m3 docker ps -aq --filter label=nca.alloc --filter status=exited | wc -l)" -eq 0 ]; }
	wait_until 180 "m3 removed its stale containers" no_stale_on_m3 || { DETAIL="m3 kept stale containers (A07)"; return 1; }
	{ pod_count_is web nginx 2 && pod_count_is olap worker 2; } || { DETAIL="duplicate instances after m3 rejoined"; return 1; }
	DETAIL="m3 killed: web and workers rescheduled, route up; m3 restarted, rejoined, stale copies removed"
}

SECRET_VALUE="live-$RANDOM-$RANDOM-$RANDOM"
HOOK_SECRET="hook-$RANDOM-$RANDOM-$RANDOM"

events_has() { nca_on m1 events list --types "$1" | python3 "$HERE/lj.py" event "$1" "$2"; }

step8() {
	printf '%s' "$SECRET_VALUE" | nca_on m1 secret set live-secret >>"$LOG" || { DETAIL="secret set failed"; return 1; }
	printf '%s' "$HOOK_SECRET" | nca_on m1 secret set hook-secret >>"$LOG" || { DETAIL="hook secret set failed"; return 1; }
	apply_blueprint nginx:mainline-alpine 2 1 || { DETAIL="apply with batch app, cron and webhook failed"; return 1; }
	wait_until 180 "batch/env running" pod_count_is batch env 1 || { DETAIL="batch/env not running"; return 1; }
	[ "$(pod_exec batch env 0 printenv LIVE_SECRET)" = "$SECRET_VALUE" ] || { DETAIL="secret not in the container environment"; return 1; }
	if nca_on m1 blueprint get | grep -qF "$SECRET_VALUE"; then DETAIL="secret value in blueprint export (G19)"; return 1; fi
	printf '%s\n' '{"name": "hello", "app": "batch", "image": "busybox:stable", "command": ["sh", "-c", "echo hello-job"]}' |
		mx m1 sh -c 'cat > /tmp/live-job.json'
	nca_on m1 jobs create /tmp/live-job.json >>"$LOG" || { DETAIL="jobs create failed"; return 1; }
	wait_until 180 "job hello completed" events_has job.completed hello || { DETAIL="job hello not completed in 180s"; return 1; }
	wait_until 180 "cron tick ran tock" events_has job.completed tock || { DETAIL="cron tick did not complete a run in 180s"; return 1; }
	wait_until 120 "signed webhook delivery" hook_has '^valid ' || { DETAIL="no signed webhook delivery in 120s"; return 1; }
	if hook_has '^invalid '; then DETAIL="a webhook delivery had a bad or missing signature"; return 1; fi
	DETAIL="job ran; cron fired; webhook deliveries signed; secret in env, not in export"
}

fetch_ca() {
	mx m1 sqlite3 -readonly /var/lib/nca/local.db "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" >"$WORK/ca.pem" 2>>"$LOG"
	grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem" && return 0
	local f
	for f in /var/lib/nca/tls/ca.pem /var/lib/nca/tls/ca.crt; do
		mx m1 cat "$f" >"$WORK/ca.pem" 2>>"$LOG" && grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem" && return 0
	done
	# Last resort: the last certificate of the chain the admin endpoint presents.
	openssl s_client -connect "$(ip_of m1):7400" -showcerts </dev/null 2>>"$LOG" |
		awk '/BEGIN CERT/{c=""} {c=c $0 "\n"} /END CERT/{last=c} END{printf "%s", last}' >"$WORK/ca.pem"
	grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem"
}

step9() {
	fetch_ca || { DETAIL="could not obtain the cluster CA"; return 1; }
	local out
	out=$(cd "$ROOT/sdk/python" &&
		NCA_ENDPOINTS="https://$(ip_of m1):7400,https://$(ip_of m2):7400,https://$(ip_of m3):7400" \
			NCA_TOKEN="$ADMIN_TOKEN" NCA_CA="$WORK/ca.pem" \
			NCA_ROUTE_HOSTS="$(ip_of m1),$(ip_of m2)" \
			PYTHONPATH="$ROOT/sdk/python/src" \
			timeout 1500 python3 -m unittest -v tests.test_sdk_end_to_end 2>&1)
	local status=$?
	printf '%s\n' "$out" >>"$LOG"
	DETAIL=$(printf '%s\n' "$out" | grep -E '^(Ran |OK|FAILED)' | tr '\n' ' ')
	return "$status"
}

step_sdk_review() {
	fetch_ca || { DETAIL="could not obtain the cluster CA"; return 1; }
	local status
	local -a cases=(tests.test_sdk_end_to_end tests.review_live)
	if [ "${SDK_REVIEW_SCOPE:-}" = features ]; then
		cases=(
			tests.review_live.LiveReview.test_PYCOR_012_cell_drain_relocates_eligible_pods_and_allows_explicit_recovery
			tests.review_live.LiveReview.test_PYCOR_012_cell_reads_are_scoped_to_placed_resources
			tests.review_live.LiveReview.test_PYCOR_012_registry_test_authenticates_without_returning_registry_credentials
		)
	fi
	(cd "$ROOT/sdk/python" &&
		NCA_ENDPOINTS="https://$(ip_of m1):7400,https://$(ip_of m2):7400,https://$(ip_of m3):7400" \
			NCA_TOKEN="$ADMIN_TOKEN" NCA_CA="$WORK/ca.pem" \
			NCA_ROUTE_HOSTS="$(ip_of m1),$(ip_of m2)" NCA_REVIEW_PREFIX="$LIVE_PREFIX" \
			SDK_REVIEW_REPORT="$WORK/evidence.jsonl" env -u PYTHONPATH \
			timeout 1500 "${SDK_PYTHON:-python3}" -m unittest -v "${cases[@]}"
	) >>"$LOG" 2>&1
	status=$?
	DETAIL="installed SDK end-to-end and rubric scenarios (see redacted log)"
	return "$status"
}

stepP4() {
	local pid rss size lines status
	sleep 10
	pid=$(mx m1 systemctl show -p MainPID --value nca)
	# shellcheck disable=SC2016 # awk's $2, not the shell's
	rss=$(mx m1 awk '/^VmRSS/ {print $2}' "/proc/$pid/status")
	size=$(stat -c %s "$NCA_BIN")
	lines=$(NCA_TOKEN="$ADMIN_TOKEN" timeout 600 python3 "$HERE/bench.py" "$(ip_of m1):7400" "$WORK/ca.pem" 2>>"$LOG")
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

step_con006() {
	local expected actual m
	expected=$(sha256sum "$NCA_BIN") || { DETAIL="cannot hash pinned nca"; return 1; }
	expected=${expected%% *}
	printf '%s  %s\n' "$expected" "$NCA_BIN" >"$WORK/binary.sha256"
	for m in "${MACHINES[@]}"; do
		actual=$(mx "$m" sha256sum /usr/local/bin/nca) || {
			DETAIL="cannot hash nca on $m"; return 1;
		}
		actual=${actual%% *}
		printf '%s  %s:/usr/local/bin/nca\n' "$actual" "$m" >>"$WORK/binary.sha256"
		[ "$actual" = "$expected" ] || { DETAIL="binary digest differs on $m"; return 1; }
	done
	if ! python3 -E "$ROOT/docs/testing/daemon/helpers/concurrency/CON-006/live.py" \
		--prefix "$LIVE_PREFIX" >"$WORK/rounds.ndjson" 2>>"$LOG"; then
		DETAIL="CLI round failed; see $LOG and $WORK/rounds.ndjson"
		return 1
	fi
	DETAIL="100 conditional and unconditional CLI rounds on 3 voters; $WORK/rounds.ndjson"
}

# ── main ───────────────────────────────────────────────────────────────────────────────────

run_step 0 setup "" step_setup
if [ "$MODE" = --provision ]; then
	run_step 1 init-and-join 0 step1
	exit "$FAILED"
fi

if [ "$MODE" = --preflight ] || [ "$MODE" = --con006-preflight ]; then
	run_step pre preflight 0 step_preflight
	exit "$FAILED"
fi

if [ "$MODE" = --con006 ]; then
	run_step 1 init-and-join 0 step1
	run_step CON006 blueprint-cas 1 step_con006
	exit "$FAILED"
fi

if [ "$MODE" = --sdk-provision ]; then
	run_step pre preflight 0 step_preflight
	run_step 1 init-and-join pre step1
	run_step SDK sdk-review 1 step_sdk_review
	exit "$FAILED"
fi

HOOK_SECRET=$HOOK_SECRET python3 "$HERE/hook_receiver.py" "$HOOK_PORT" "$WORK/hook.log" >>"$LOG" 2>&1 &
HOOK_PID=$!
: >"$WORK/hook.log"

run_step 1 init-and-join 0 step1
run_step 2 deploy 1 step2
run_step 3 dns-and-policy 2 step3
run_step 4 route-per-ingress 2 step4
run_step 5 scale-and-update 2 step5
run_step 6 persistent-volume 2 step6
run_step 7 machine-loss 2 step7
run_step 8 job-cron-webhook-secret 1 step8
run_step 9 sdk-end-to-end 1 step9
run_step P4 bench 1 stepP4
exit "$FAILED"
