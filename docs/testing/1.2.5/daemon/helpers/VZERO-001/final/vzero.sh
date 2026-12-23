#!/usr/bin/env bash
# The machines of the VZERO-001 / VZERO-002 live check (plans/1.2.2/implementation.md, "Evidence
# required to ship"). vzero.py is the entry point and calls this script; it only reuses lib.sh:
#
#   vzero.sh up NCA_BIN WORK     three machines: m1 `nca setup` (controller, ingress), m2 joins as a
#                                worker with --ingress, m3 joins as a worker without it; saves
#                                the CLI context "vzero" under WORK/home and the admin key in WORK/api_key (0600)
#   vzero.sh down WORK           removes the containers, volumes and network of the prefix
#
# WORK is private (never inside the evidence directory): it holds the API key and the images tar.
# Environment: LIVE_PREFIX (nca-vzero), LIVE_SUBNET_PREFIX (172.31.246), LIVE_CPUS, LIVE_MEMORY.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd) # this copy lives under docs/testing/1.2.5
HERE=$ROOT/scripts/live                        # lib.sh takes lj.py and the machine Dockerfile from HERE
ACTION=${1:?up|down}
if [ "$ACTION" = up ]; then
	NCA_BIN=${2:?path of the nca binary}
	WORK=${3:?work directory}
else
	WORK=${2:?work directory}
fi
export NCA_BIN
mkdir -p "$WORK"
LOG=$WORK/live.log
LIVE_PREFIX=${LIVE_PREFIX:-nca-vzero}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246}
LIVE_MACHINES=3
# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
# The workload (vzero_server.py) needs a Python image; the proxy needs Caddy and CoreDNS. All three are loaded
# into every machine, so the app image is already present on every worker when a wake is timed.
LIVE_IMAGES=("${VZERO_IMAGE:-python:3.11-alpine}" "$CADDY_IMAGE" "$RESOLVER_IMAGE")

machines_ready() { nca_on m1 machines | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if sum(1 for m in d["items"] if m.get("state", m.get("status")) == "active") >= int(sys.argv[1]) else 1)' "$1"; }

join_machine() { # M ROLE [JOIN FLAGS...]: invite on m1, join M with the token
	local m=$1 role=$2 out join label=()
	shift 2
	[ "$role" = worker ] && label=(--label vzero=worker)
	out=$(nca_on m1 machine invite --role "$role" "${label[@]}") || { log "invite for $m failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { log "no value in the invite for $m"; return 1; }
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG" || { log "join of $m failed"; return 1; }
}

up() {
	local m out key
	[ -x "$NCA_BIN" ] || { echo "NCA_BIN $NCA_BIN is not executable" >&2; return 1; }
	for m in "${MACHINES[@]}"; do
		if docker container inspect "$(ctr "$m")" >/dev/null 2>&1 || docker volume inspect "$(ctr "$m")-docker" >/dev/null 2>&1; then
			echo "the prefix $LIVE_PREFIX already has resources (container or volume of $m)" >&2
			return 2
		fi
	done
	if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then
		echo "the network $LIVE_NET already exists" >&2
		return 2
	fi
	build_machine_image || return 1
	pull_and_save_images || return 1
	start_machines || return 1
	prepare_machines || return 1
	rm -f "$WORK/images.tar"
	# 1.2.5 gives a pod its network itself: the machines start as a Docker host does, FORWARD on DROP.
	for m in "${MACHINES[@]}"; do
		log "FORWARD on $m before: $(mx "$m" iptables -S FORWARD </dev/null | head -n 1)"
		mx "$m" iptables -P FORWARD DROP </dev/null || return 1
		log "FORWARD on $m set: $(mx "$m" iptables -S FORWARD </dev/null | head -n 1)"
	done
	out=$(MX_TIMEOUT=180 nca_on m1 setup --name vzero --advertise "$(ip_of m1):7400") || { echo "nca setup failed" >&2; return 1; }
	key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { echo "no api_key in the setup output" >&2; return 1; }
	(umask 077 && printf '%s\n' "$key" >"$WORK/api_key") || return 1
	join_machine m2 worker --ingress || return 1
	join_machine m3 worker || return 1
	wait_until 180 "3 machines active" machines_ready 3 || { echo "machines did not show 3 active in 180 s" >&2; return 1; }
	mkdir -p "$WORK/home"
	HOME=$WORK/home "$NCA_BIN" context add vzero --endpoint "$(ip_of m1):7400" --api-key-stdin <"$WORK/api_key" >>"$LOG" 2>&1 ||
		{ echo "context add failed" >&2; return 1; }
}

# teardown, repeated until none of the prefix's containers, volumes or network is left: a machine whose
# inner engine is still unmounting can survive the first `docker rm -f`
leftovers() {
	local m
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
		leftovers || return 0
		sleep 5
	done
	echo "the prefix $LIVE_PREFIX still has resources after 5 attempts" >&2
	return 1
}

case $ACTION in
up)
	up
	rc=$?
	[ "$rc" = 0 ] && exit 0
	# an up that found the prefix taken must not remove what is not ours
	[ "$rc" = 2 ] || [ "${VZERO_KEEP:-0}" = 1 ] || down_all
	exit "$rc"
	;;
down) down_all ;;
*) echo "usage: vzero.sh up NCA_BIN WORK | down WORK" >&2; exit 2 ;;
esac
