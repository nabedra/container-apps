#!/usr/bin/env bash
# The machines and registries of the PYV-008 live check (sdk/python/tests/test_release_1_2_2.py). It reuses
# lib.sh the way vzero.sh does:
#
#   pyv008.sh up NCA_BIN WORK   two machines: m1 `nca init` (controller, ingress), m2 joins as a worker with
#                               --ingress. A registry:2.8.3 with basic auth (user and password made up here) and an
#                               open registry:2.8.3, both on the machines' network and listed as insecure registries
#                               by the machines' engines, each holding one small image. Saves the CLI context "live"
#                               under WORK/home and writes WORK/live.env (mode 0600): the environment the test reads.
#   pyv008.sh down WORK         removes the containers, volumes and network of the prefix
#
# WORK is private (never inside the evidence directory): it holds the API key, the registry password and the images tar.
# Environment: LIVE_PREFIX (nca-pyv), LIVE_SUBNET_PREFIX (172.31.241), LIVE_CPUS, LIVE_MEMORY,
# PYV_MACHINE_IMAGE (an existing machine image, default nca-vzero-machine:1; built from Dockerfile.machine when absent).
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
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
LIVE_PREFIX=${LIVE_PREFIX:-nca-pyv}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241}
LIVE_MACHINES=3
# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
MACHINES=(m1 m2)
PYV_MACHINE_IMAGE=${PYV_MACHINE_IMAGE:-nca-vzero-machine:1}
if docker image inspect "$PYV_MACHINE_IMAGE" >/dev/null 2>&1; then LIVE_IMAGE=$PYV_MACHINE_IMAGE; fi
WORKLOAD_IMAGE=busybox:stable
LIVE_IMAGES=("$WORKLOAD_IMAGE" "$CADDY_IMAGE" "$RESOLVER_IMAGE")
REGISTRY_IMAGE=registry:2.8.3
REG_PRIVATE_IP=$LIVE_SUBNET_PREFIX.40
REG_OPEN_IP=$LIVE_SUBNET_PREFIX.41
REG_USER=pyv-bot
reg_private() { printf '%s-reg-private' "$LIVE_PREFIX"; }
reg_open() { printf '%s-reg-open' "$LIVE_PREFIX"; }

machines_ready() { nca_on m1 machines | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if sum(1 for m in d["items"] if m.get("state", m.get("status")) == "active") >= int(sys.argv[1]) else 1)' "$1"; }

join_worker() { # M [JOIN FLAGS...]: invite on m1, join M with the token
	local m=$1 out join
	shift
	out=$(nca_on m1 machine invite --role worker) || { log "invite for $m failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { log "no value in the invite for $m"; return 1; }
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG" || { log "join of $m failed"; return 1; }
}

# The machines' engines reach the two registries over plain HTTP; the bridge address keeps clear of the outer network.
engine_config() {
	cat <<EOF
{
  "bip": "10.210.0.1/24",
  "storage-driver": "overlay2",
  "log-driver": "json-file",
  "log-opts": {"max-size": "10m", "max-file": "2"},
  "insecure-registries": ["$REG_PRIVATE_IP:5000", "$REG_OPEN_IP:5000"]
}
EOF
}

prepare_engines() {
	local m
	for m in "${MACHINES[@]}"; do
		wait_until 180 "inner docker on $m" inner_docker_up "$m" || return 1
		engine_config | mx "$m" sh -c 'cat > /etc/docker/daemon.json' || return 1
		mx "$m" systemctl restart docker || return 1
		wait_until 180 "inner docker on $m after restart" inner_docker_up "$m" || return 1
		log "loading images into $m"
		timeout 600 docker exec -i "$(ctr "$m")" docker load <"$WORK/images.tar" >>"$LOG" 2>&1 || return 1
		docker cp "$NCA_BIN" "$(ctr "$m"):/usr/local/bin/nca" >>"$LOG" 2>&1 || return 1
	done
}

start_registries() {
	local password
	password=$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')
	(umask 077 && printf '%s\n' "$password" >"$WORK/registry_password") || return 1
	mkdir -p "$WORK/auth"
	REG_PASSWORD=$password python3 -c '
import os, bcrypt
user, password = os.environ["REG_USER"], os.environ["REG_PASSWORD"].encode()
print(user + ":" + bcrypt.hashpw(password, bcrypt.gensalt(rounds=10)).decode())' >"$WORK/auth/htpasswd" || return 1
	docker run -d --name "$(reg_private)" --network "$LIVE_NET" --ip "$REG_PRIVATE_IP" --cpus 1 --memory 512m \
		-v "$WORK/auth:/auth:ro" -e REGISTRY_AUTH=htpasswd -e REGISTRY_AUTH_HTPASSWD_REALM=pyv008 \
		-e REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd "$REGISTRY_IMAGE" >>"$LOG" 2>&1 || return 1
	docker run -d --name "$(reg_open)" --network "$LIVE_NET" --ip "$REG_OPEN_IP" --cpus 1 --memory 512m \
		"$REGISTRY_IMAGE" >>"$LOG" 2>&1 || return 1
}

# One small image in each registry, pushed from m1's engine. The login that pushes is removed again: the daemon
# must pull with the credentials of the declaration, not with a login the engine kept.
push_images() {
	local private=$REG_PRIVATE_IP:5000/pyv/web:1 open=$REG_OPEN_IP:5000/pyv/site:1
	mx m1 docker tag "$WORKLOAD_IMAGE" "$private" >>"$LOG" 2>&1 || return 1
	mx m1 docker tag "$WORKLOAD_IMAGE" "$open" >>"$LOG" 2>&1 || return 1
	wait_until 60 "registries answer" sh -c "curl -fsS -o /dev/null http://$REG_OPEN_IP:5000/v2/ && curl -sS -o /dev/null -w '%{http_code}' http://$REG_PRIVATE_IP:5000/v2/ | grep -q 401" || return 1
	mx m1 docker push "$open" >>"$LOG" 2>&1 || return 1
	mx m1 docker login -u "$REG_USER" --password-stdin "$REG_PRIVATE_IP:5000" <"$WORK/registry_password" >>"$LOG" 2>&1 || return 1
	mx m1 docker push "$private" >>"$LOG" 2>&1 || return 1
	mx m1 docker logout "$REG_PRIVATE_IP:5000" >>"$LOG" 2>&1 || return 1
	# nothing of either image stays in the engines, so a pull has to go through a registry
	mx m1 docker rmi "$private" "$open" >>"$LOG" 2>&1 || return 1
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
	docker image inspect "$LIVE_IMAGE" >/dev/null 2>&1 || build_machine_image || return 1
	pull_and_save_images || return 1
	start_machines || return 1
	start_registries || { echo "registries did not start" >&2; return 1; }
	prepare_engines || return 1
	push_images || { echo "pushing the images failed" >&2; return 1; }
	rm -f "$WORK/images.tar"
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || { echo "nca install on $m failed" >&2; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	out=$(MX_TIMEOUT=180 nca_on m1 init --name pyv008 --advertise "$(ip_of m1):7400") || { echo "nca init failed" >&2; return 1; }
	key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || { echo "no api_key in the init output" >&2; return 1; }
	(umask 077 && printf '%s\n' "$key" >"$WORK/api_key") || return 1
	join_worker m2 --ingress || return 1
	wait_until 180 "2 machines active" machines_ready 2 || { echo "machines did not show 2 active in 180 s" >&2; return 1; }
	mkdir -p "$WORK/home"
	HOME=$WORK/home "$NCA_BIN" context add live --endpoint "$(ip_of m1):7400" --api-key-stdin <"$WORK/api_key" >>"$LOG" 2>&1 ||
		{ echo "context add failed" >&2; return 1; }
	(
		umask 077
		{
			printf 'export NCA_ENDPOINT=%s\n' "https://$(ip_of m1):7400"
			printf 'export NCA_API_KEY=%s\n' "$key"
			printf 'export NCA_BIN=%s\n' "$NCA_BIN"
			printf 'export NCA_BIN_HOME=%s\n' "$WORK/home"
			printf 'export PYV008_PRIVATE_REF=%s\n' "$REG_PRIVATE_IP:5000/pyv/web:1"
			printf 'export PYV008_OPEN_REF=%s\n' "$REG_OPEN_IP:5000/pyv/site:1"
			printf 'export PYV008_REGISTRY_USER=%s\n' "$REG_USER"
			printf 'export PYV008_REGISTRY_PASSWORD=%s\n' "$(cat "$WORK/registry_password")"
		} >"$WORK/live.env"
	) || return 1
}

# teardown, repeated until none of the prefix's containers, volumes or network is left
leftovers() {
	local m
	for m in "${MACHINES[@]}"; do
		docker container inspect "$(ctr "$m")" >/dev/null 2>&1 && return 0
		docker volume inspect "$(ctr "$m")-docker" >/dev/null 2>&1 && return 0
	done
	docker container inspect "$(reg_private)" >/dev/null 2>&1 && return 0
	docker container inspect "$(reg_open)" >/dev/null 2>&1 && return 0
	docker network inspect "$LIVE_NET" >/dev/null 2>&1
}
down_all() {
	local i
	for i in 1 2 3 4 5; do
		docker rm -f "$(reg_private)" "$(reg_open)" >/dev/null 2>&1 || true
		teardown
		leftovers || return 0
		sleep 5
	done
	echo "the prefix $LIVE_PREFIX still has resources after 5 attempts" >&2
	return 1
}

case $ACTION in
up)
	export REG_USER
	up
	rc=$?
	[ "$rc" = 0 ] && exit 0
	# an up that found the prefix taken must not remove what is not ours
	[ "$rc" = 2 ] || [ "${PYV_KEEP:-0}" = 1 ] || down_all
	exit "$rc"
	;;
down) down_all ;;
*) echo "usage: pyv008.sh up NCA_BIN WORK | down WORK" >&2; exit 2 ;;
esac
