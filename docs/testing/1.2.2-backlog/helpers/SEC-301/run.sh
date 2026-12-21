#!/usr/bin/env bash
# SEC-301. Stages (run from anywhere in WSL):
#   up product|control    4 idle machines (fleet fixture), a test CA trusted by them, the receiver and capture endpoint in the client
#                         container, the handler image in the fixture registry, e2fsprogs and loop nodes on m3
#                         (control: the mutant binary ~/nca123/rel/mut-SEC-301, built from join-token-in-capacity-needed.patch)
#   run product|control   check.py against that cluster (writes assets/SEC-301/<label>/)
#   clean                 the cluster, the handler image and the work folder; `clean mutant` also deletes the mutant binary
#   export LIVE_PREFIX=nca-bl-sec301 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t8 (the defaults here)
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec301} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
ASSETS="$REPO/docs/testing/1.2.2-backlog/evidence/assets/SEC-301"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_WORK=$WORK FLEET_SIZE=4
cd "$REPO"
stage=${1:-}
label=${2:-product}

binary() { if [ "$label" = control ]; then echo "$HOME/nca123/rel/mut-SEC-301"; else echo "$HOME/nca123/rel/nca-f9505e7c"; fi; }

up() {
    export NCA_BIN
    NCA_BIN=$(binary)
    mkdir -p "$ASSETS/$label" "$WORK"
    {
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "uptime $(uptime)"
        echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
    } | tee "$ASSETS/$label/up.log"
    bash "$HERE/../shared/fleet.sh" up "$ASSETS/$label/fleet.log" >>"$ASSETS/$label/up.log" 2>&1 || { tail -5 "$ASSETS/$label/fleet.log"; exit 2; }
    tail -2 "$ASSETS/$label/fleet.log" | tee -a "$ASSETS/$label/up.log"
    # a throwaway test CA, trusted by the 4 machines, and the leaf of the receiver (IP <subnet>.30)
    pki="$WORK/pki"
    rm -rf "$pki"; mkdir -p "$pki"
    (
        cd "$pki" || exit 2
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=sec301-receiver-ca" \
            -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
        openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out srv.key 2>/dev/null
        openssl req -new -key srv.key -out srv.csr -subj "/CN=sec301-receiver" 2>/dev/null
        printf 'subjectAltName=IP:%s.30\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$LIVE_SUBNET_PREFIX" >ext
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext 2>/dev/null
    ) || exit 2
    for m in m1 m2 m3 m4; do
        docker cp "$pki/ca.crt" "$LIVE_PREFIX-$m:/usr/local/share/ca-certificates/sec301-receiver-ca.crt"
        docker exec "$LIVE_PREFIX-$m" update-ca-certificates >/dev/null 2>&1
    done
    client="$LIVE_PREFIX-client"
    docker exec "$client" sh -c 'rm -rf /tmp/sec301; mkdir -p /tmp/sec301/out'
    for f in srv.crt srv.key; do docker cp "$pki/$f" "$client:/tmp/sec301/$f"; done
    docker cp "$HERE/receiver.py" "$client:/tmp/sec301/receiver.py"
    docker exec -d "$client" python3 /tmp/sec301/receiver.py /tmp/sec301/srv.crt /tmp/sec301/srv.key /tmp/sec301/out
    for _ in $(seq 30); do docker exec "$client" test -e /tmp/sec301/out/ready && break; sleep 1; done
    docker exec "$client" test -e /tmp/sec301/out/ready || { echo "receiver did not start"; exit 2; }
    echo "receiver and capture endpoint up in the client container" | tee -a "$ASSETS/$label/up.log"
    # the handler image: python slim + the SDK of this clone + handler.py
    ctx="$WORK/hctx"; rm -rf "$ctx"; mkdir -p "$ctx"
    cp -rL sdk/python/src/nabedra_container_apps "$ctx/nabedra_container_apps"
    find "$ctx" -name __pycache__ -prune -exec rm -rf {} +
    cp "$HERE/handler.py" "$ctx/handler.py"
    printf 'FROM python:3.14-slim-trixie\nCOPY nabedra_container_apps /app/nabedra_container_apps\nENV PYTHONPATH=/app PYTHONUNBUFFERED=1\nCOPY handler.py /handler.py\n' >"$ctx/Dockerfile"
    docker build -q -t nca-bl-sec301-handler:1 "$ctx" >/dev/null || exit 2
    port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
    docker tag nca-bl-sec301-handler:1 "$port/live/sec301-handler:1"
    docker push -q "$port/live/sec301-handler:1" >/dev/null || exit 2
    echo "handler image id $(docker image inspect -f '{{.Id}}' nca-bl-sec301-handler:1) pushed as $LIVE_SUBNET_PREFIX.29:5000/live/sec301-handler:1" | tee -a "$ASSETS/$label/up.log"
    # m3 holds the volume: e2fsprogs for the file system the machine makes, loop device nodes
    docker exec "$LIVE_PREFIX-m3" sh -ec 'apt-get update -qq >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null && which mkfs.ext4' >>"$ASSETS/$label/up.log" 2>&1 || { echo "e2fsprogs failed"; exit 2; }
    docker exec "$LIVE_PREFIX-m3" sh -c 'for i in $(seq 0 127); do [ -e /dev/loop$i ] || mknod /dev/loop$i b 7 $i; done'
    echo "up done; uptime $(uptime)" | tee -a "$ASSETS/$label/up.log"
}

run() {
    out=${SEC301_OUT:-$ASSETS/$label}
    mkdir -p "$out"
    {
        echo "uptime start $(uptime)"
        python3 "$HERE/check.py" "$label" "$out"
        echo "exit code $?"
        echo "uptime end $(uptime)"
    } 2>&1 | tee "$out/run.log"
}

clean() {
    bash "$HERE/../shared/fleet.sh" clean >/dev/null 2>&1
    for ref in $(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '/live/sec301-handler:1$|^nca-bl-sec301-handler:1$'); do docker image rm "$ref" >/dev/null 2>&1; done
    rm -rf "$WORK"
    [ "$label" = mutant ] && rm -f "$HOME/nca123/rel/mut-SEC-301"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX"), networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX"), volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX"), images $(docker images --format '{{.Repository}}' | grep -c sec301)"
}

case $stage in
    up | run | clean) "$stage" ;;
    *) echo "usage: run.sh up product|control | run product|control | clean [mutant]"; exit 2 ;;
esac
