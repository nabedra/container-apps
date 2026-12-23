#!/usr/bin/env bash
# The 3-machine cluster of VSTART-001 and its local registry.
# Copy of ../cluster.sh for the final round. One change for the commit that ships: 1.2.5 removed
# `nca install` and `nca init`, so a binary that has `nca setup` is started with `nca setup`
# (and `nca join` installs the daemon). A binary without it is started as before.
# Usage: cluster.sh up NAME NCA_BINARY | down NAME | host-images-down
# NAME is a suffix (`a` for the build under test, `c` for the control): containers are nca-ts-NAME-*.
# Needs on the host: nca-live-machine:1 (built from scripts/live/Dockerfile.machine), registry:2.8.3,
# caddy:2.10.2, coredns/coredns:1.13.1.
set -euo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../../../.." && pwd)
HERE=$ROOT/scripts/live
cmd=$1
name=${2:-a}
export LIVE_PREFIX=nca-ts-$name
export LIVE_SUBNET_PREFIX=${VSTART_SUBNET:-172.31.236}
export LIVE_CPUS=4 LIVE_MEMORY=4g LIVE_MACHINES=3
# The nginx manifest PERF-011 used (docs/testing/daemon/evidence/laptop-followup/assets/PERF-011-paired-attempt-2/selected-log.txt).
NGINX_DIGEST=sha256:0616b208d25086f7a903e993626c56193787307fec4423bf7d3ce77194d2b1c5
WORK=${VSTART_WORK:-$HOME/nca127/work-t-start}/$name
LOG=$WORK/fixture.log
umask 077
mkdir -p "$WORK"
# shellcheck source=/dev/null
source <(sed 's/\r$//' "$HERE/lib.sh")
# lib.sh names the machine image after the prefix; like live.sh, use the shared one instead.
LIVE_IMAGE=${VSTART_MACHINE_IMAGE:-nca-live-machine:1}
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000
REG=$(ctr registry)

join_machine() {
	local machine=$1 token
	token=$(nca_on m1 machine invite --role controller | python3 "$HERE/lj.py" get value)
	printf '%s\n' "$token" |
		nca_on "$machine" join --peer "$(ip_of m1):7400" --token-stdin \
			--advertise "$(ip_of "$machine"):7400" >>"$LOG"
}

healthy() {
	nca_on m1 machines |
		python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 3 or any(m["state"] != "active" for m in i))' &&
		nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}

up() {
	local binary=$1 m port host_ref conf
	test -x "$binary"
	if "$binary" setup --help >/dev/null 2>&1; then start=setup; else start=init; fi
	printf 'cluster_started_with nca %s\n' "$start"
	: >"$LOG"
	docker image inspect "$LIVE_IMAGE" registry:2.8.3 "$CADDY_IMAGE" "$RESOLVER_IMAGE" >/dev/null
	if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then echo "network $LIVE_NET exists" >&2; exit 1; fi
	start_machines
	docker run -d --name "$REG" --network "$LIVE_NET" --ip "${REGISTRY%:*}" -p 127.0.0.1::5000 \
		-v "$REG-data:/var/lib/registry" registry:2.8.3 >>"$LOG"
	port=$(docker port "$REG" 5000/tcp)
	wait_until 30 "registry" curl -fsS "http://$port/v2/"
	docker image inspect "nginx@$NGINX_DIGEST" >/dev/null 2>&1 || docker pull -q "nginx@$NGINX_DIGEST" >>"$LOG"
	host_ref=$port/vstart/nginx:perf011
	docker tag "nginx@$NGINX_DIGEST" "$host_ref"
	docker push "$host_ref" >>"$LOG" 2>&1
	docker image rm "$host_ref" >>"$LOG" 2>&1
	docker save -o "$WORK/images.tar" "$CADDY_IMAGE" "$RESOLVER_IMAGE"
	for m in "${MACHINES[@]}"; do
		conf=$(mx "$m" cat /etc/docker/daemon.json |
			python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$REGISTRY")
		printf '%s\n' "$conf" | mx "$m" sh -ec 'cat > /etc/docker/daemon.json'
		mx "$m" systemctl restart docker
		wait_until 90 "inner docker on $m" inner_docker_up "$m"
		mx "$m" docker load <"$WORK/images.tar" >>"$LOG"
		mx "$m" docker pull "$REGISTRY/vstart/nginx@$NGINX_DIGEST" >>"$LOG" 2>&1
		docker cp "$binary" "$(ctr "$m"):/usr/local/bin/nca"
		if [ "$start" = init ]; then
			mx "$m" nca install >>"$LOG" 2>&1
			wait_until 60 "nca socket on $m" mx "$m" test -S /run/nca/nca.sock
		fi
	done
	rm -f "$WORK/images.tar"
	nca_on m1 "$start" --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
		python3 "$HERE/lj.py" get api_key >"$WORK/api_key"
	join_machine m2
	join_machine m3
	wait_until 150 "three active controllers" healthy
	nca_on m1 version >"$WORK/version.json" 2>/dev/null || true
	printf 'image %s\n' "$REGISTRY/vstart/nginx@$NGINX_DIGEST"
	for m in "${MACHINES[@]}"; do printf '%s ' "$m"; mx "$m" nca version; mx "$m" sha256sum /usr/local/bin/nca; done
}

down() {
	docker rm -f "$REG" >/dev/null 2>&1 || true
	docker volume rm "$REG-data" >/dev/null 2>&1 || true
	teardown
	rm -f "$WORK/api_key" "$WORK/images.tar"
}

case $cmd in
up) up "$3" ;;
down) down ;;
host-images-down) docker image rm "nginx@$NGINX_DIGEST" >/dev/null 2>&1 || true ;;
*) echo "usage: cluster.sh up NAME BINARY | down NAME | host-images-down" >&2; exit 2 ;;
esac
