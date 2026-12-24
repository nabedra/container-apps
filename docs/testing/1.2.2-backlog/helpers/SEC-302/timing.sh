#!/usr/bin/env bash
# SEC-302, timing part (TIMING-EXPECTATIONS.md). Stages (run from anywhere in WSL):
#   up [dry]     4 idle machines (fleet fixture: m1 to m3 will be controllers, m4 the worker), a test CA trusted by them, the receiver in the
#                client container, the handler image in the fixture registry. Binary ~/nca123/rel/nca-acee3f27.
#   run [dry]    timing.py against that cluster. Output: assets/SEC-302/timing/ (dry: <clone>/.run/timing-dry/, never committed)
#   clean        the cluster, the handler image and the work folder
#   defaults: LIVE_PREFIX=nca-bl-sec302 LIVE_SUBNET_PREFIX=172.31.236 LIVE_CLONE=t2
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec302} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_WORK=$WORK FLEET_SIZE=4
export NCA_BIN=$HOME/nca123/rel/nca-acee3f27
cd "$REPO"
stage=${1:-}
mode=${2:-product}
if [ "$mode" = dry ]; then OUT="$REPO/.run/timing-dry"; else OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/SEC-302/rerun/timing"; fi

up() {
    mkdir -p "$OUT" "$WORK"
    {
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "uptime $(uptime)"
        echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
    } | tee "$OUT/up.log"
    bash "$HERE/../shared/fleet.sh" up "$OUT/fleet.log" >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/fleet.log"; exit 2; }
    tail -2 "$OUT/fleet.log" | tee -a "$OUT/up.log"
    # a throwaway test CA, trusted by the machines, and the leaf of the webhook receiver (IP <subnet>.30)
    pki="$WORK/pki"
    rm -rf "$pki"; mkdir -p "$pki"
    (
        cd "$pki" || exit 2
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=sec302-receiver-ca" \
            -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
        openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out srv.key 2>/dev/null
        openssl req -new -key srv.key -out srv.csr -subj "/CN=sec302-receiver" 2>/dev/null
        printf 'subjectAltName=IP:%s.30\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$LIVE_SUBNET_PREFIX" >ext
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext 2>/dev/null
    ) || exit 2
    for m in m1 m2 m3 m4; do
        docker cp "$pki/ca.crt" "$LIVE_PREFIX-$m:/usr/local/share/ca-certificates/sec302-receiver-ca.crt"
        docker exec "$LIVE_PREFIX-$m" update-ca-certificates >/dev/null 2>&1
    done
    client="$LIVE_PREFIX-client"
    docker exec "$client" sh -c 'rm -rf /tmp/sec302; mkdir -p /tmp/sec302/out'
    for f in srv.crt srv.key; do docker cp "$pki/$f" "$client:/tmp/sec302/$f"; done
    docker cp "$HERE/receiver.py" "$client:/tmp/sec302/receiver.py"
    docker exec -d "$client" python3 /tmp/sec302/receiver.py /tmp/sec302/srv.crt /tmp/sec302/srv.key /tmp/sec302/out
    for _ in $(seq 30); do docker exec "$client" test -e /tmp/sec302/out/ready && break; sleep 1; done
    docker exec "$client" test -e /tmp/sec302/out/ready || { echo "receiver did not start"; exit 2; }
    echo "receiver up in the client container" | tee -a "$OUT/up.log"
    # the handler image: python slim + the SDK of this clone + handler.py (as in run.sh)
    ctx="$WORK/hctx"; rm -rf "$ctx"; mkdir -p "$ctx"
    cp -rL sdk/python/src/nabedra_container_apps "$ctx/nabedra_container_apps"
    find "$ctx" -name __pycache__ -prune -exec rm -rf {} +
    cp "$HERE/handler.py" "$ctx/handler.py"
    printf 'FROM python:3.14-slim-trixie\nCOPY nabedra_container_apps /app/nabedra_container_apps\nENV PYTHONPATH=/app PYTHONUNBUFFERED=1\nCOPY handler.py /handler.py\n' >"$ctx/Dockerfile"
    docker build -q -t nca-bl-sec302-handler:1 "$ctx" >/dev/null || exit 2
    port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
    docker tag nca-bl-sec302-handler:1 "$port/live/sec302-handler:1"
    docker push -q "$port/live/sec302-handler:1" >/dev/null || exit 2
    echo "handler image id $(docker image inspect -f '{{.Id}}' nca-bl-sec302-handler:1) pushed as $LIVE_SUBNET_PREFIX.29:5000/live/sec302-handler:1" | tee -a "$OUT/up.log"
    echo "up done; uptime $(uptime)" | tee -a "$OUT/up.log"
}

run() {
    mkdir -p "$OUT"
    {
        echo "uptime start $(uptime)"
        python3 -B "$HERE/timing.py" "$mode" "$OUT"
        echo "exit code $?"
        echo "uptime end $(uptime)"
    } 2>&1 | tee "$OUT/run.log"
}

clean() {
    bash "$HERE/../shared/fleet.sh" clean >/dev/null 2>&1
    for ref in $(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '/live/sec302-handler:1$|^nca-bl-sec302-handler:1$'); do docker image rm "$ref" >/dev/null 2>&1; done
    rm -rf "$WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX"), networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX"), volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX"), images $(docker images --format '{{.Repository}}' | grep -c sec302)"
}

case $stage in
    up | run | clean) "$stage" ;;
    *) echo "usage: timing.sh up [dry] | run [dry] | clean"; exit 2 ;;
esac
