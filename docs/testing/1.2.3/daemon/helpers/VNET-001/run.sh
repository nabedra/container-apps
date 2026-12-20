#!/usr/bin/env bash
# VNET-001 (network bytes counted by where they go): three Docker machines, a usage receiver and an outside HTTP
# server, then the seven steps of the record. Built on scripts/live/lib.sh (not edited); every Docker object
# has the prefix nca-rel- (containers nca-rel-vnet-m1..m3 and nca-rel-vnet-client, network nca-rel-vnet-net,
# volumes nca-rel-vnet-mN-docker, image nca-rel-vnet-machine:1).
#
#   run.sh              up, check, down            (the whole run; the machines are removed at the end)
#   run.sh up           build what is needed and bring up the three machines and the client host, leave them
#   run.sh check        the seven steps of VNET-001 against machines that are up (needs `up` first)
#   run.sh down         remove the containers, volumes and network of the prefix (images stay)
#
# The machines (all on the Docker network nca-rel-vnet-net, 172.31.236.0/24; pods are on each machine's own
# bridge, and between machines on the WireGuard overlay `nca-wg`):
#   m1 .11  `nca init`, controller, ingress (the route `sink.vnet.test` is served here)
#   m2 .12  worker, machine label vnet=a
#   m3 .13  worker, machine label vnet=b
#   client .30  python:3.11-slim-bookworm, NOT a cluster member: the usage receiver (https :8443, a test CA that the
#               machines trust), the outside HTTP server (http :8081) and the outside client of steps 2 and 3
# Reuse for another live check: `run.sh up`, then talk to the cluster with the key in $WORK/api_key
# (endpoint https://172.31.236.11:7400, CLI context `vnet` under $WORK/home), and `run.sh down`.
#
# Environment: NCA_BIN (the nca binary; default daemon/target/release/nca, built through `~/nca123/bin/cg` when
# missing), VNET_WORK (default <repo>/.run/vnet001, holds the API key: never commit it), VNET_OUT (where the
# check writes its assets), VNET_KEEP=1 (do not remove the machines after the whole run), LIVE_CPUS (2),
# LIVE_MEMORY (3g), LIVE_SUBNET_PREFIX (172.31.236).
set -uo pipefail

VHERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$VHERE/../../../../../.." && pwd)
HERE=$ROOT/scripts/live # lib.sh builds the machine image from $HERE/Dockerfile.machine and uses $HERE/lj.py
MODE=${1:-all}
WORK=${VNET_WORK:-$ROOT/.run/vnet001}
OUT=${VNET_OUT:-$ROOT/docs/testing/1.2.3/daemon/evidence/network_metering/assets/VNET-001}
LOG=$WORK/live.log
mkdir -p "$WORK"
[ "$MODE" = check ] || : >"$LOG"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-rel-vnet}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236}
export LIVE_MACHINES=3
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
case $LIVE_PREFIX in nca-rel-*) ;; *) echo "LIVE_PREFIX must start with nca-rel-" >&2; exit 2 ;; esac
# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
# What the machines load: the workload image (python, small) and the proxy's two images.
WORKLOAD_IMAGE=${WORKLOAD_IMAGE:-python:3.11-alpine}
LIVE_IMAGES=("$WORKLOAD_IMAGE" "$CADDY_IMAGE" "$RESOLVER_IMAGE")
export NCA_BIN

machines_ready() { nca_on m1 machines | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if sum(1 for m in d["items"] if m.get("state", m.get("status")) == "active") >= int(sys.argv[1]) else 1)' "$1"; }

join_machine() { # M LABEL [JOIN FLAGS...]: invite a worker with the machine label on m1, join M with the token
	local m=$1 label=$2 out join
	shift 2
	out=$(nca_on m1 machine invite --role worker --label "$label") || { log "invite for $m failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { log "no value in the invite for $m"; return 1; }
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG" || { log "join of $m failed"; return 1; }
}

make_pki() { # a test CA, and a server certificate for the client host's address
	local d=$WORK/pki
	rm -rf "$d"
	mkdir -p "$d"
	openssl req -x509 -newkey rsa:2048 -nodes -keyout "$d/ca.key" -out "$d/ca.crt" -subj /CN=vnet-test-ca -days 2 >>"$LOG" 2>&1 || return 1
	printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >"$d/ext"
	openssl req -newkey rsa:2048 -nodes -keyout "$d/srv.key" -out "$d/srv.csr" -subj /CN=vnet-receiver >>"$LOG" 2>&1 || return 1
	openssl x509 -req -in "$d/srv.csr" -CA "$d/ca.crt" -CAkey "$d/ca.key" -CAcreateserial -out "$d/srv.crt" -days 2 -extfile "$d/ext" >>"$LOG" 2>&1
	chmod 644 "$d"/*
}

start_client_host() {
	docker rm -f "$(ctr client)" >/dev/null 2>&1 || true
	docker run -d --name "$(ctr client)" --network "$LIVE_NET" --ip "$CLIENT_IP" --cpus 1 --memory 1g \
		-v "$VHERE:/helpers:ro" -v "$WORK/pki:/pki:ro" -e PYTHONDONTWRITEBYTECODE=1 \
		"$CLIENT_IMAGE" sleep infinity >>"$LOG" 2>&1 || return 1
	docker exec "$(ctr client)" mkdir -p /data || return 1
	docker exec -d "$(ctr client)" python3 /helpers/receiver.py || return 1
	docker exec -d -e PORT=8081 "$(ctr client)" python3 /helpers/server.py || return 1
	wait_until 30 "receiver and outside server listening" docker exec "$(ctr client)" python3 -c '
import socket
for p in (8443, 8081):
    socket.create_connection(("127.0.0.1", p), 2).close()'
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
	if [ ! -x "$NCA_BIN" ]; then
		echo "building nca (release) through cg" >&2
		(cd "$ROOT/daemon" && nice -n 19 ~/nca123/bin/cg build --release --locked) >>"$LOG" 2>&1
		[ -x "$NCA_BIN" ] || { echo "no nca binary at $NCA_BIN" >&2; return 1; }
	fi
	[ "$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)" -gt 42 ] || { echo "the Windows disk has 42 GB or less free" >&2; return 1; }
	make_pki || { echo "could not make the test CA" >&2; return 1; }
	build_machine_image || { echo "docker build of Dockerfile.machine failed" >&2; return 1; }
	pull_and_save_images || { echo "images" >&2; return 1; }
	start_machines || { echo "docker run of the machines failed" >&2; return 1; }
	prepare_machines || { echo "inner Docker did not come up or image load failed" >&2; return 1; }
	rm -f "$WORK/images.tar"
	for m in "${MACHINES[@]}"; do
		# the test CA before the daemon starts: the usage receiver is an https host with this certificate
		docker cp "$WORK/pki/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/vnet-test-ca.crt" >>"$LOG" 2>&1 &&
			mx "$m" update-ca-certificates >>"$LOG" 2>&1 || { echo "installing the test CA on $m failed" >&2; return 1; }
		mx "$m" nca install >>"$LOG" 2>&1 || { echo "nca install on $m failed" >&2; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	out=$(MX_TIMEOUT=180 nca_on m1 init --name vnet --advertise "$(ip_of m1):7400") || { echo "nca init failed" >&2; return 1; }
	key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { echo "no api_key in the init output" >&2; return 1; }
	(umask 077 && printf '%s\n' "$key" >"$WORK/api_key") || return 1
	join_machine m2 vnet=a || return 1
	join_machine m3 vnet=b || return 1
	wait_until 180 "3 machines active" machines_ready 3 || { echo "machines did not show 3 active in 180 s" >&2; return 1; }
	mkdir -p "$WORK/home"
	HOME=$WORK/home "$NCA_BIN" context add vnet --endpoint "$(ip_of m1):7400" --api-key-stdin <"$WORK/api_key" >>"$LOG" 2>&1 ||
		{ echo "context add failed" >&2; return 1; }
	start_client_host || { echo "the client host did not start" >&2; return 1; }
	echo "up: machines m1 m2 m3 on $LIVE_NET ($LIVE_SUBNET_PREFIX.0/24), client host $CLIENT_IP, key in $WORK/api_key"
}

# Repeated until none of the prefix's containers, volumes or network is left (an inner engine that is still
# unmounting can survive the first `docker rm -f`). Only the prefix's own objects.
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

check() {
	export VNET_WORK=$WORK VNET_OUT=$OUT VNET_PREFIX=$LIVE_PREFIX VNET_SUBNET=$LIVE_SUBNET_PREFIX
	mkdir -p "$OUT"
	python3 "$VHERE/vnet001.py"
}

case $MODE in
up) up; rc=$?; [ "$rc" = 0 ] || { [ "$rc" = 2 ] || down_all; }; exit "$rc" ;;
check) check ;;
down) down_all ;;
all)
	up
	rc=$?
	if [ "$rc" = 0 ]; then check; rc=$?; fi
	if [ "$rc" != 2 ] && [ "${VNET_KEEP:-0}" != 1 ]; then down_all; fi
	exit "$rc"
	;;
*) echo "usage: run.sh [up|check|down]" >&2; exit 2 ;;
esac
