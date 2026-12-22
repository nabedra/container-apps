#!/usr/bin/env bash
# EDGE-304: the cluster of the check. `live prepare` (four machines), then on every machine the daemon configuration
# (capacity_grace 10 s, the fake metadata service) and trust for the registry proxy, the proxy and the metadata
# service in the client container, one image in the locked repository, then `live enroll`.
# Usage: up.sh OUT_DIR      env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN
set -euo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: up.sh OUT_DIR}")
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SUB=$LIVE_SUBNET_PREFIX
PROXY=$SUB.30:5005
say() { echo "$(date -u +%T) $*" | tee -a "$OUT/up.log"; }
mkdir -p "$OUT"
say "uptime $(uptime)"

~/nca123/bin/live prepare >>"$OUT/up.log" 2>&1
say "prepared"
for m in m1 m2 m3 m4; do
    printf '{"capacity_grace": {"secs": 10, "nanos": 0}, "metadata_url": "http://%s.30:8081"}\n' "$SUB" |
        docker exec -i "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat > /etc/nca/config.json; chmod 600 /etc/nca/config.json'
    # Read first, write after: the file must not be truncated while it is read.
    conf=$(docker exec "$LIVE_PREFIX-$m" cat /etc/docker/daemon.json |
        python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"].append(sys.argv[1]); print(json.dumps(c))' "$PROXY")
    printf '%s\n' "$conf" | docker exec -i "$LIVE_PREFIX-$m" sh -ec 'cat > /etc/docker/daemon.json; systemctl reload docker'
done
cp "$HERE/proxy.py" "$HERE/imds.py" "$WORK/signals/"
docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081
docker exec -d "$LIVE_PREFIX-client" python3 /signals/proxy.py 5005 "$SUB.29:5000" /signals
sleep 2
for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" docker info --format '{{range .RegistryConfig.IndexConfigs}}{{.Name}} secure={{.Secure}} {{end}}' |
        grep -q "$PROXY secure=false" || { say "$m does not trust the proxy"; exit 2; }
done

port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp | head -1)
ref=$port/locked/edge304:1
printf 'FROM busybox:stable\nRUN echo %s > /edge304\n' "$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')" |
    docker build -q -t "$ref" - >>"$OUT/up.log" 2>&1
docker push "$ref" >>"$OUT/up.log" 2>&1
docker image rm "$ref" >/dev/null
say "image $PROXY/locked/edge304:1 pushed"

~/nca123/bin/live enroll >>"$OUT/up.log" 2>&1
say "enrolled; uptime $(uptime)"
