#!/usr/bin/env bash
# up.sh: bring up the cluster and every harness piece the SDK live tests ask for. One command:
#
#     scripts/live/sdk/up.sh          (then: scripts/live/sdk/run-tests.sh [unittest arguments])
#
# It builds nothing but the images: the release binary must exist (daemon/target/release/nca, built
# with ~/nca110/bin/cg build --release --locked, or NCA_BIN). What it starts, all named <prefix>-*
# (default nca-w2, subnet 172.31.246.0/24):
#   - three machines m1 m2 m3 (privileged systemd + inner Docker + `nca daemon`), all controllers
#     (voters), ingress on m1 and m2, admin certificate also naming 127.0.0.1 (for the proxy);
#   - the client container (python:3.11-slim-trixie, the SDK source at /sdk, this folder at
#     /harness, the nca binary and a CLI context `live` under /tmp/work/home);
#   - a private entry to that registry (authregistry.py in the client, port 5001, user w2user, random
#     password in the env file) for the private-image cases;
#   - a registry:2 (unauthenticated, http, the machines' engines list it as insecure) holding
#     <reg>/live/pin:v1 v2 v3 (three different images; tests move `latest` through the registry API);
#   - the host-side control server (hostctl.py, bound to the network gateway) behind the fault command;
#   - a test CA, the HTTPS webhook receiver in the client (hook_recv.py, every delivery kept) with the CA
#     installed on the machines, the pki of the verifying proxy (tcpproxy.py);
#   - a read key and an infrastructure key issued from the cluster;
#   - the handler image nca-w2-pyhandler:1 (Python 3.11 + the SDK) loaded on every machine.
# Everything the tests need is written to $W2_WORK/live.env (docker --env-file format, mode 0600).
# Logs: $W2_WORK/live.log (default /home/dev/nca110/w2-scripts/run). No key is ever logged.
set -uo pipefail
# shellcheck source=scripts/live/sdk/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
: >"$LOG"
GW=$GATEWAY
die() { printf 'up.sh: %s (see %s)\n' "$*" "$LOG" >&2; exit 1; }
step() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"; log "$*"; }

free_gb=$(df -BG --output=avail /mnt/c 2>/dev/null | tail -1 | tr -dc '0-9')
[ -z "$free_gb" ] || [ "$free_gb" -gt 60 ] || die "host disk has only ${free_gb} GB free"
[ -x "$NCA_BIN" ] || die "no release binary at $NCA_BIN"

# ── images and machines ─────────────────────────────────────────────────────────────────────────
step "teardown of an earlier $LIVE_PREFIX cluster"
teardown_all
rm -f "$ENV_FILE"
step "machine image and handler image"
build_machine_image || die "docker build of Dockerfile.machine"
ctx=$(mktemp -d)
cp -r "$ROOT/sdk/python/src" "$ctx/src"
printf 'FROM python:3.11-slim-trixie\nCOPY src /opt/nca\nENV PYTHONPATH=/opt/nca PYTHONDONTWRITEBYTECODE=1\n' >"$ctx/Dockerfile"
docker build -q -t "$PYHANDLER_IMAGE" "$ctx" >>"$LOG" 2>&1 || die "docker build of the handler image"
rm -rf "$ctx"
LIVE_IMAGES+=("$PYHANDLER_IMAGE")
# the ingress resolver of 1.1.0 (daemon/src/proxy/mod.rs RESOLVER_IMAGE): the machines have no way to pull it from inside the lab network
RESOLVER_IMAGE=$(sed -n 's/^pub const RESOLVER_IMAGE: &str = "\(.*\)";/\1/p' "$ROOT/daemon/src/proxy/mod.rs")
[ -n "$RESOLVER_IMAGE" ] && LIVE_IMAGES+=("$RESOLVER_IMAGE")
pull_and_save_images || die "pulling the images"
step "starting ${#MACHINES[@]} machines"
start_machines || die "docker run of the machines"

docker run -d --name "$(registry_name)" --network "$LIVE_NET" --ip "$REG_IP" --cpus 1 --memory 512m \
	registry:2.8.3 >>"$LOG" 2>&1 || die "registry did not start"

daemon_json() {
	cat <<EOF
{
  "bip": "10.210.0.1/24",
  "storage-driver": "overlay2",
  "log-driver": "json-file",
  "log-opts": {"max-size": "10m", "max-file": "2"},
  "insecure-registries": ["$REG_IP:$REG_PORT", "$CLIENT_IP:$PRIVATE_PORT"]
}
EOF
}
for m in "${MACHINES[@]}"; do
	wait_until 180 "inner docker on $m" inner_docker_up "$m" || die "inner docker on $m"
	daemon_json | mx "$m" sh -c 'cat > /etc/docker/daemon.json' || die "daemon.json on $m"
	mx "$m" systemctl restart docker || die "docker restart on $m"
	wait_until 120 "inner docker on $m after restart" inner_docker_up "$m" || die "inner docker restart on $m"
	timeout 600 docker exec -i "$(ctr "$m")" docker load <"$WORK/images.tar" >>"$LOG" 2>&1 || die "image load on $m"
	docker cp "$NCA_BIN" "$(ctr "$m"):/usr/local/bin/nca" >>"$LOG" 2>&1 || die "copy of nca to $m"
done

step "registry content: $REG_IP:$REG_PORT/live/pin:v1 v2 v3"
for v in 1 2 3; do
	printf 'FROM busybox:stable\nRUN echo v%s > /marker\n' "$v" | mx m1 docker build -q -t "$REG_IP:$REG_PORT/live/pin:v$v" - >>"$LOG" 2>&1 || die "build of pin:v$v"
	mx m1 docker push "$REG_IP:$REG_PORT/live/pin:v$v" >>"$LOG" 2>&1 || die "push of pin:v$v"
done
# the handler image goes through the registry too: the daemon resolves an image name with the engine's distribution API, which a local-only name fails
HANDLER_REF="$REG_IP:$REG_PORT/live/pyhandler:1"
mx m1 docker tag "$PYHANDLER_IMAGE" "$HANDLER_REF" >>"$LOG" 2>&1 || die "tag of the handler image"
mx m1 docker push "$HANDLER_REF" >>"$LOG" 2>&1 || die "push of the handler image"
# busybox goes through the local registry as well: image resolution against Docker Hub answers unavailable when Hub rate-limits, which fails unrelated tests
mx m1 docker tag busybox:stable "$REG_IP:$REG_PORT/live/busybox:stable" >>"$LOG" 2>&1 && mx m1 docker push "$REG_IP:$REG_PORT/live/busybox:stable" >>"$LOG" 2>&1 || die "push of busybox"

# ── pki: one test CA, a leaf for the webhook receiver and one for the verifying proxy ─────────────────────
step "test CA"
d=$WORK/pki
rm -rf "$d"
mkdir -p "$d/proxy" "$d/hook"
ec=(-newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes)
openssl req -x509 "${ec[@]}" -keyout "$d/ca.key" -out "$d/ca.crt" -subj /CN=w2-test-ca -days 3 \
	-addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign -addext subjectKeyIdentifier=hash >>"$LOG" 2>&1 || die "test CA"
leaf() { # NAME IP
	printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n' "$2" >"$d/$1/ext"
	openssl req "${ec[@]}" -keyout "$d/$1/srv.key" -out "$d/$1/srv.csr" -subj "/CN=$1" >>"$LOG" 2>&1 &&
		openssl x509 -req -in "$d/$1/srv.csr" -CA "$d/ca.crt" -CAkey "$d/ca.key" -CAcreateserial -out "$d/$1/srv.crt" -days 3 -extfile "$d/$1/ext" >>"$LOG" 2>&1 &&
		cp "$d/ca.crt" "$d/$1/ca.crt"
}
leaf hook "$CLIENT_IP" && leaf proxy 127.0.0.1 || die "test leaves"
for m in "${MACHINES[@]}"; do
	docker cp "$d/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/w2-hook.crt" >>"$LOG" 2>&1 &&
		mx "$m" update-ca-certificates >>"$LOG" 2>&1 || die "test CA on $m"
done

# ── the cluster: three controllers ──────────────────────────────────────────────────────────────────────────
step "install, init m1, join m2 and m3 as controllers"
for m in "${MACHINES[@]}"; do
	mx "$m" nca install >>"$LOG" 2>&1 || die "nca install on $m"
	wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || die "no socket on $m"
done
out=$(MX_TIMEOUT=180 nca_on m1 init --name w2 --advertise "$(ip_of m1):7400" --admin-san 127.0.0.1) || die "nca init"
key=$(printf '%s' "$out" | python3 "$HERE/lj.py" get api_key) || die "no api_key in the init output"
join() { # M [--ingress]
	local m=$1 token
	shift
	token=$(nca_on m1 machine invite --role controller | python3 "$HERE/lj.py" get value) || die "invite for $m"
	printf '%s' "$token" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" \
		--admin-san 127.0.0.1 "$@" >>"$LOG" || die "join of $m"
}
join m2 --ingress
join m3
wait_until 180 "3 machines active" sh -c "docker exec $(ctr m1) nca --json machines | python3 $HERE/lj.py machines-ready 3" || die "machines are not all active"
wait_until 120 "three voters" sh -c "docker exec $(ctr m1) nca --json cluster status | python3 $HERE/lj.py len voter_ids | grep -qx 3" || die "no three voters"

# ── the client container ────────────────────────────────────────────────────────────────────────────────────
step "client container ($CLIENT_IMAGE)"
docker run -d --name "$(ctr client)" --network "$LIVE_NET" --ip "$CLIENT_IP" --cpus 1 --memory 1g \
	-v "$ROOT/sdk/python:/sdk:ro" -v "$SDKH:/harness:ro" -e PYTHONDONTWRITEBYTECODE=1 \
	"$CLIENT_IMAGE" sleep infinity >>"$LOG" 2>&1 || die "client container"
docker cp "$NCA_BIN" "$(ctr client):/usr/local/bin/nca" >>"$LOG" 2>&1 || die "nca into the client"
docker exec "$(ctr client)" mkdir -p /tmp/work/home >>"$LOG" 2>&1
docker cp "$d/proxy" "$(ctr client):/tmp/pki-proxy" >>"$LOG" 2>&1 && docker cp "$d/hook" "$(ctr client):/tmp/pki-hook" >>"$LOG" 2>&1 || die "pki into the client"
printf '%s\n' "$key" | docker exec -i -e HOME=/tmp/work/home "$(ctr client)" nca context add live --endpoint "$(ip_of m1):7400" --api-key-stdin >>"$LOG" 2>&1 || die "context add"
docker exec -d "$(ctr client)" python3 /harness/hook_recv.py 8443 /tmp/pki-hook /tmp/work/deliveries.ndjson >>"$LOG" 2>&1
private_pass=$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')
docker exec -d "$(ctr client)" python3 /harness/authregistry.py "$REG_IP" "$REG_PORT" "$PRIVATE_PORT" w2user "$private_pass" >>"$LOG" 2>&1

# ── the host-side control server, the keys ─────────────────────────────────────────────────────────────────
step "hostctl on $GW:$HOSTCTL_PORT"
setsid nohup python3 "$SDKH/hostctl.py" "$LIVE_PREFIX" "$GW" "$HOSTCTL_PORT" "$LIVE_SUBNET_PREFIX" >>"$LOG" 2>&1 &
echo $! >"$WORK/hostctl.pid"
disown $! 2>/dev/null || true
wait_until 20 "hostctl" curl -fsS "http://$GW:$HOSTCTL_PORT/ping" || die "hostctl does not answer"

step "read and infrastructure keys"
keys=$(printf '%s\n' "$key" | docker exec -i -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of m1):7400" "$(ctr client)" python3 -c '
import os, sys
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=sys.stdin.read().strip()) as c:
    print(c.tokens.create(scope="read", expires_in="12h").value)
    print(c.tokens.create(scope="infrastructure", expires_in="12h").value)
' 2>>"$LOG") || die "token issue"
read_key=$(printf '%s\n' "$keys" | sed -n 1p)
infra_key=$(printf '%s\n' "$keys" | sed -n 2p)
[ -n "$read_key" ] && [ -n "$infra_key" ] || die "empty keys"

others="https://$(ip_of m2):7400,https://$(ip_of m3):7400"
(
	umask 077
	cat >"$ENV_FILE" <<EOF
NCA_ENDPOINT=https://$(ip_of m1):7400
NCA_API_KEY=$key
NCA_OTHER_ENDPOINTS=$others
NCA_ROUTE_HOSTS=$(ip_of m1),$(ip_of m2)
NCA_BAD_SAN_ENDPOINT=https://$(ctr m1):7400
NCA_LIVE_PREFIX=lt
NCA_LIVE_HOSTCTL=http://$GW:$HOSTCTL_PORT
NCA_LIVE_FAULT_CMD=/harness/fault
NCA_LIVE_CONTROLLERS=$(ip_of m1):7400,$(ip_of m2):7400,$(ip_of m3):7400
NCA_STOP_CONTROLLERS=/harness/fault stop $(ip_of m2) && /harness/fault stop $(ip_of m3)
NCA_START_CONTROLLERS=/harness/fault start $(ip_of m2) && /harness/fault start $(ip_of m3)
NCA_LIVE_REGISTRY=$REG_IP:$REG_PORT
NCA_LIVE_PRIVATE_REGISTRY=$CLIENT_IP:$PRIVATE_PORT
NCA_LIVE_PRIVATE_USER=w2user
NCA_LIVE_PRIVATE_PASSWORD=$private_pass
NCA_READ_KEY=$read_key
NCA_INFRA_KEY=$infra_key
NCA_BIN=/usr/local/bin/nca
NCA_BIN_HOME=/tmp/work/home
NCA_LIVE_PY_IMAGE=$HANDLER_REF
NCA_LIVE_IMAGE=$REG_IP:$REG_PORT/live/busybox:stable
NCA_HARNESS_DIR=/harness
NCA_PROXY_PKI=/tmp/pki-proxy
NCA_HOOK_URL=https://$CLIENT_IP:8443/
NCA_HOOK_SECRET=w2-hook-secret
NCA_HOOK_STORE=/tmp/work/deliveries.ndjson
NCA_MACHINE_IPS=$(ip_of m1),$(ip_of m2),$(ip_of m3)
PYTHONPATH=/sdk/src
PYTHONDONTWRITEBYTECODE=1
EOF
)
step "up: env file $ENV_FILE (mode 0600); run the tests with scripts/live/sdk/run-tests.sh"
