#!/usr/bin/env bash
# VUSE-001 and VQUO-001: the repeats on three Docker machines. Built on scripts/live/lib.sh (not edited) and
# modelled on helpers/VNET-001/run.sh (not edited). Every Docker object has the prefix nca-rel-live-
# (containers nca-rel-live-m1..m3 and nca-rel-live-client, network nca-rel-live-net, volumes nca-rel-live-mN-docker).
# The machine image nca-rel-vnet-machine:1 (built by the VNET-001 run) is reused: nothing is built.
#
#   run.sh up       bring up the three machines and the client host, leave them
#   run.sh vuse     the first scenario of VUSE-001 (second live repeat) against machines that are up; assets go to
#                   usage_webhook/assets/VUSE-001-live-2 (override with LIVE_ASSETS); the first repeat's are never touched
#   run.sh vquo     the first two steps of VQUO-001 against machines that are up (after vuse)
#   run.sh down     remove the containers, volumes and network of the prefix (images stay)
#
# The machines (Docker network nca-rel-live-net, 172.31.240.0/24):
#   m1 .11  `nca init`, controller, ingress
#   m2 .12  worker, machine label live=a
#   m3 .13  worker, machine label live=a  (the first repeat had live=b here, so its app made three series)
#   client .30  python:3.11-slim-bookworm, NOT a cluster member: the usage receiver (https :8443, a test CA that the
#               machines trust). It checks every body with the SDK's webhook.verify_usage as it arrives.
# The admin key is written to $WORK/api_key (never committed; $WORK is under .run/, which git ignores).
#
# Environment: NCA_BIN (the nca binary; default daemon/target/release/nca), LIVE_WORK (default <repo>/.run/live),
# LIVE_CPUS (2), LIVE_MEMORY (3g), LIVE_SUBNET_PREFIX (172.31.240).
set -uo pipefail

VHERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$VHERE/../../../../../.." && pwd)
HERE=$ROOT/scripts/live # lib.sh and lj.py
MODE=${1:-}
WORK=${LIVE_WORK:-$ROOT/.run/live}
EVID=$ROOT/docs/testing/1.2.3/daemon/evidence
LOG=$WORK/live.log
mkdir -p "$WORK"
[ "$MODE" = up ] && : >"$LOG"
export LIVE_PREFIX=nca-rel-live
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240}
export LIVE_MACHINES=3
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
case $LIVE_PREFIX in nca-rel-*) ;; *) echo "LIVE_PREFIX must start with nca-rel-" >&2; exit 2 ;; esac
# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGE=nca-rel-vnet-machine:1 # reuse; lib.sh would name it nca-rel-live-machine:1
WORKLOAD_IMAGE=${WORKLOAD_IMAGE:-python:3.11-alpine}
LIVE_IMAGES=("$WORKLOAD_IMAGE" "$CADDY_IMAGE" "$RESOLVER_IMAGE")
export NCA_BIN

machines_ready() { nca_on m1 machines | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if sum(1 for m in d["items"] if m.get("state", m.get("status")) == "active") >= int(sys.argv[1]) else 1)' "$1"; }

join_machine() { # M LABEL
	local m=$1 label=$2 out join
	out=$(nca_on m1 machine invite --role worker --label "$label") || { log "invite for $m failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { log "no value in the invite for $m"; return 1; }
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" >>"$LOG" || { log "join of $m failed"; return 1; }
}

make_pki() { # a test CA, and a server certificate for the client host's address
	local d=$WORK/pki
	rm -rf "$d"
	mkdir -p "$d"
	openssl req -x509 -newkey rsa:2048 -nodes -keyout "$d/ca.key" -out "$d/ca.crt" -subj /CN=live-test-ca -days 2 >>"$LOG" 2>&1 || return 1
	printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >"$d/ext"
	openssl req -newkey rsa:2048 -nodes -keyout "$d/srv.key" -out "$d/srv.csr" -subj /CN=live-receiver >>"$LOG" 2>&1 || return 1
	openssl x509 -req -in "$d/srv.csr" -CA "$d/ca.crt" -CAkey "$d/ca.key" -CAcreateserial -out "$d/srv.crt" -days 2 -extfile "$d/ext" >>"$LOG" 2>&1
	chmod 644 "$d"/*
}

start_client_host() {
	docker rm -f "$(ctr client)" >/dev/null 2>&1 || true
	# the SDK source is mounted read-only so that the receiver can call webhook.verify_usage on arrival
	docker run -d --name "$(ctr client)" --network "$LIVE_NET" --ip "$CLIENT_IP" --cpus 1 --memory 1g \
		-v "$VHERE:/helpers:ro" -v "$WORK/pki:/pki:ro" -v "$ROOT/sdk/python/src:/sdk:ro" -e PYTHONDONTWRITEBYTECODE=1 \
		"$CLIENT_IMAGE" sleep infinity >>"$LOG" 2>&1 || return 1
	docker exec "$(ctr client)" mkdir -p /data || return 1
	docker exec -d "$(ctr client)" python3 /helpers/receiver.py || return 1
	wait_until 30 "receiver listening" docker exec "$(ctr client)" python3 -c '
import socket
socket.create_connection(("127.0.0.1", 8443), 2).close()'
}

up() {
	local m out key
	for m in "${MACHINES[@]}"; do
		if docker container inspect "$(ctr "$m")" >/dev/null 2>&1 || docker volume inspect "$(ctr "$m")-docker" >/dev/null 2>&1; then
			echo "the prefix $LIVE_PREFIX already has resources (container or volume of $m): run 'run.sh down' first" >&2
			return 2
		fi
	done
	if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then
		echo "the network $LIVE_NET already exists: run 'run.sh down' first" >&2
		return 2
	fi
	[ -x "$NCA_BIN" ] || { echo "no nca binary at $NCA_BIN" >&2; return 1; }
	docker image inspect "$LIVE_IMAGE" >/dev/null 2>&1 || { echo "image $LIVE_IMAGE is missing" >&2; return 1; }
	[ "$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)" -gt 42 ] || { echo "the Windows disk has 42 GB or less free" >&2; return 1; }
	make_pki || { echo "could not make the test CA" >&2; return 1; }
	pull_and_save_images || { echo "images" >&2; return 1; }
	start_machines || { echo "docker run of the machines failed" >&2; return 1; }
	prepare_machines || { echo "inner Docker did not come up or image load failed" >&2; return 1; }
	rm -f "$WORK/images.tar"
	for m in "${MACHINES[@]}"; do
		docker cp "$WORK/pki/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/live-test-ca.crt" >>"$LOG" 2>&1 &&
			mx "$m" update-ca-certificates >>"$LOG" 2>&1 || { echo "installing the test CA on $m failed" >&2; return 1; }
		mx "$m" nca install >>"$LOG" 2>&1 || { echo "nca install on $m failed" >&2; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	out=$(MX_TIMEOUT=180 nca_on m1 init --name live --advertise "$(ip_of m1):7400") || { echo "nca init failed" >&2; return 1; }
	key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { echo "no api_key in the init output" >&2; return 1; }
	(umask 077 && printf '%s\n' "$key" >"$WORK/api_key") || return 1
	join_machine m2 live=a || return 1
	join_machine m3 live=a || return 1
	wait_until 180 "3 machines active" machines_ready 3 || { echo "machines did not show 3 active in 180 s" >&2; return 1; }
	start_client_host || { echo "the client host did not start" >&2; return 1; }
	echo "up: machines m1 m2 m3 on $LIVE_NET ($LIVE_SUBNET_PREFIX.0/24), client host $CLIENT_IP, key in $WORK/api_key"
}

leftovers() {
	local m
	docker container inspect "$(ctr client)" >/dev/null 2>&1 && return 0
	for m in "${MACHINES[@]}"; do
		docker container inspect "$(ctr "$m")" >/dev/null 2>&1 && return 0
		docker volume inspect "$(ctr "$m")-docker" >/dev/null 2>&1 && return 0
	done
	docker network inspect "$LIVE_NET" >/dev/null 2>&1
}
down_all() {
	local i
	for i in 1 2 3 4 5; do
		teardown
		leftovers || { echo "down: containers, volumes and network of $LIVE_PREFIX removed"; return 0; }
		sleep 5
	done
	echo "the prefix $LIVE_PREFIX still has resources after 5 attempts" >&2
	return 1
}

drive() { # SCRIPT ASSETS_DIR
	export LIVE_WORK=$WORK LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_OUT=$2 LIVE_SECRET=dummy-live-secret
	mkdir -p "$2"
	python3 "$VHERE/$1"
}

case $MODE in
up) up; rc=$?; [ "$rc" = 0 ] || { [ "$rc" = 2 ] || down_all; }; exit "$rc" ;;
vuse)
	ASSETS=${LIVE_ASSETS:-$EVID/usage_webhook/assets/VUSE-001-live-2}
	drive vuse001.py "$ASSETS"
	rc=$?
	cp "$LOG" "$ASSETS/up-log.txt" 2>/dev/null
	exit "$rc" ;;
vquo) drive vquo001.py "$EVID/quota/assets/VQUO-001-live" ;;
down) down_all ;;
*) echo "usage: run.sh up|vuse|vquo|down" >&2; exit 2 ;;
esac
