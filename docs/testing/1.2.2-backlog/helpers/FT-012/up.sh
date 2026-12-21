#!/usr/bin/env bash
# FT-012: a fresh cluster of THREE Docker machines (m1 init, m2 and m3 joined as controllers: 3 voters), the
# fixture registry at <subnet>.29:5000 (the real one), and in front of it the logging proxy (proxy.py) at
# <subnet>.27:5000, reached from every machine as ft012.registry.test:5000 (a line in each machine's /etc/hosts).
# Each machine's Docker engine trusts that name as an insecure registry and runs with its debug log on, so the
# journal shows every API call the daemon makes to it. The two app images are built on this host from the local
# busybox and pushed to the real registry (not through the proxy); they are never loaded into a machine by hand.
# Usage: LIVE_PREFIX=nca-bl-ft012 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t13 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean      removes the machines, client, registry, proxy, network and local images.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
MACHINES=(m1 m2 m3)
PROXY_IP=$LIVE_SUBNET_PREFIX.27
REG_HOST=ft012.registry.test
IMAGES=("$LIVE_PREFIX-a:1" "$LIVE_PREFIX-b:1")

if [ "${2:-}" = clean ]; then
    docker rm -f "$(ctr proxy)" >/dev/null 2>&1
    for i in "${IMAGES[@]}"; do docker image rm "$i" >/dev/null 2>&1; done
    docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -E "/live/ft012[ab]:" | xargs -r docker image rm >/dev/null 2>&1
    clean
    exit 0
fi

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2

# The proxy: mode file and request log in $WORK/proxy (bind-mounted at /ctl).
mkdir -p "$WORK/proxy"
: >"$WORK/proxy/requests.jsonl"
echo pass >"$WORK/proxy/mode"
rm -f "$WORK/proxy/ready"
cp "$SELF/proxy.py" "$WORK/proxy/proxy.py"
docker run -d --name "$(ctr proxy)" --network "$LIVE_NET" --ip "$PROXY_IP" --cpus 0.5 --memory 256m \
    -v "$WORK/proxy:/ctl" -e UPSTREAM_HOST="${REGISTRY%:*}" "$CLIENT_IMAGE" python -u /ctl/proxy.py >>"$LOG" 2>&1 ||
    { echo "proxy did not start" >>"$OUTLOG"; exit 2; }
wait_until 30 "proxy ready" test -f "$WORK/proxy/ready" || { echo "proxy not ready" >>"$OUTLOG"; exit 2; }

# Every machine: the proxy's name resolves to the proxy, the engine trusts it, the engine's debug log is on.
for machine in "${MACHINES[@]}"; do
    conf=$(mx "$machine" cat /etc/docker/daemon.json |
        python3 -c 'import json,sys; c=json.load(sys.stdin); c["debug"]=True; c["insecure-registries"]=[sys.argv[1], sys.argv[2]]; print(json.dumps(c))' "$REGISTRY" "$REG_HOST:5000")
    printf '%s\n' "$conf" | mx "$machine" sh -ec 'cat > /etc/docker/daemon.json'
    mx "$machine" sh -ec "grep -v ' $REG_HOST\$' /etc/hosts > /tmp/hosts.new; echo '$PROXY_IP $REG_HOST' >> /tmp/hosts.new; cat /tmp/hosts.new > /etc/hosts"
    mx "$machine" systemctl restart docker
    wait_until 90 "inner Docker on $machine" inner_docker_up "$machine" || { echo "docker on $machine" >>"$OUTLOG"; exit 2; }
done

umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
wait_until 180 "three active machines, three voters" three_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "three machines active, three voters; $(uptime)" >>"$OUTLOG"

# Two images, different digests. The health path answers 200 while /tmp/ok exists (the start command creates it,
# so a restart of the container heals it); removing the file inside the container makes the liveness check fail.
BUILD=$WORK/app-image
for x in a b; do
    mkdir -p "$BUILD/$x"
    cat >"$BUILD/$x/Dockerfile" <<EOF
FROM busybox:stable
RUN mkdir -p /www/cgi-bin && echo $x > /www/id && \
    printf '#!/bin/sh\nif [ -e /tmp/ok ]; then echo "Content-type: text/plain"; echo; echo ok; else echo "Status: 500 Unhealthy"; echo "Content-type: text/plain"; echo; echo bad; fi\n' > /www/cgi-bin/health && \
    chmod +x /www/cgi-bin/health
CMD ["sh", "-c", "touch /tmp/ok; exec httpd -f -p 8080 -h /www"]
EOF
    docker build --pull=false --provenance=false --sbom=false -q -t "$LIVE_PREFIX-$x:1" "$BUILD/$x" >>"$LOG" 2>&1 ||
        { echo "image build failed ($x)" >>"$OUTLOG"; exit 2; }
done
# Push to the real registry (through the published loopback port), never through the proxy.
port=$(docker port "$(ctr registry)" 5000/tcp)
for x in a b; do
    ref=$port/live/ft012$x:1
    docker tag "$LIVE_PREFIX-$x:1" "$ref"
    docker push "$ref" >>"$LOG" 2>&1 || { echo "push failed ($x)" >>"$OUTLOG"; exit 2; }
    docker image rm "$ref" >/dev/null 2>&1
    echo "image ft012$x pushed, host id $(docker image inspect "$LIVE_PREFIX-$x:1" --format '{{.Id}}')" >>"$OUTLOG"
done
