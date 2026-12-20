#!/usr/bin/env bash
# COR-319: the live cluster with a slow registry. Usage: live-up.sh BINARY
#   live prepare; then (a) a throttling proxy at <subnet>.28:5000 in front of the fixture registry (<subnet>.29:5000),
#   (b) the proxy added to the insecure registries of every machine's Docker, (c) three images with a layer of random
#   bytes of their own (slowa, slowb, slowc, plus slowt for the timing test) pushed to the fixture registry, which no
#   machine holds; then live enroll; then one timed pull of slowt through the proxy on m4 (the measured pull time).
# Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE (as for every live record), PULL_S (default 20).
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export NCA_BIN=${1:?binary}
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
PULL_S=${PULL_S:-20}
RUN=$HOME/nca123/$LIVE_CLONE/.run
NET=$LIVE_PREFIX-net
REAL=$LIVE_SUBNET_PREFIX.29:5000
SLOW=$LIVE_SUBNET_PREFIX.28:5000
LOGDIR=$HOME/nca123/live-$LIVE_PREFIX/slowreg
mkdir -p "$RUN" "$LOGDIR"
uptime
sha256sum "$NCA_BIN"
~/nca123/bin/live prepare >"$RUN/live-prepare.log" 2>&1; echo "prepare $?"
: >"$LOGDIR/proxy.jsonl"
docker run -d --name "$LIVE_PREFIX-slowreg" --network "$NET" --ip "${SLOW%:*}" \
    -v "$HERE/slowreg.py:/w/slowreg.py:ro" -v "$LOGDIR:/log" \
    -e UP="$REAL" -e PULL_S="$PULL_S" -e LOG=/log/proxy.jsonl \
    python:3.11-slim-bookworm python3 /w/slowreg.py >/dev/null; echo "slowreg $?"
for m in m1 m2 m3 m4; do
    c=$LIVE_PREFIX-$m
    conf=$(docker exec "$c" cat /etc/docker/daemon.json | python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=sorted(set(c.get("insecure-registries",[]))|{sys.argv[1]}); print(json.dumps(c))' "$SLOW")
    printf '%s\n' "$conf" | docker exec -i "$c" sh -ec 'cat > /etc/docker/daemon.json'
    docker exec "$c" systemctl restart docker
done
for m in m1 m2 m3 m4; do
    for i in $(seq 1 60); do docker exec "$LIVE_PREFIX-$m" docker version --format '{{.Server.Version}}' >/dev/null 2>&1 && break; sleep 1; done
done
echo "docker restarted on all machines"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
for name in slowa slowb slowc slowt; do
    ref=$port/live/$name:1
    printf 'FROM busybox:stable\nRUN head -c 1048576 /dev/urandom > /blob.bin\n' | docker build -q --provenance=false --sbom=false -t "$ref" - >/dev/null || { echo "build $name failed"; exit 2; }
    docker push "$ref" >/dev/null 2>&1 || { echo "push $name failed"; exit 2; }
    docker image rm "$ref" >/dev/null 2>&1
done
echo "images pushed: slowa slowb slowc slowt"
~/nca123/bin/live enroll >"$RUN/live-enroll.log" 2>&1; echo "enroll $?"
tail -2 "$RUN/live-enroll.log"
# the timed pull through the proxy (one machine, an image no machine has)
t0=$(date +%s%3N)
docker exec "$LIVE_PREFIX-m4" docker pull "$SLOW/live/slowt:1" >/dev/null 2>&1; rc=$?
t1=$(date +%s%3N)
echo "timing pull slowt on m4: rc $rc, $((t1 - t0)) ms (PULL_S $PULL_S)"
docker exec "$LIVE_PREFIX-m4" docker image rm "$SLOW/live/slowt:1" >/dev/null 2>&1
~/nca123/bin/live cli m1 cluster status | head -c 400
echo
uptime
