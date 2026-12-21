#!/usr/bin/env bash
# Start the FT-014 stub registry as container $LIVE_PREFIX-stub at <subnet>.31 on the cluster's network and let the
# machines' Docker treat it as an insecure (plain HTTP) registry. Usage: stub-up.sh OUT_DIR
#   port 5000 silent (the criteria), 5001 half (a manifest, then a layer that stops halfway), 5002 silent (tag probe).
# Needs LIVE_PREFIX and LIVE_SUBNET_PREFIX; the cluster ($LIVE_PREFIX-net, machines m1..m4) is up.
set -eu
OUT=$(realpath -m "${1:?usage: stub-up.sh OUT_DIR}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mkdir -p "$OUT"
docker rm -f "$LIVE_PREFIX-stub" >/dev/null 2>&1 || true
rm -f "$OUT/connections.jsonl" "$OUT/manifest-digest.txt"
docker run -d --name "$LIVE_PREFIX-stub" --network "$LIVE_PREFIX-net" --ip "$LIVE_SUBNET_PREFIX.31" \
    -v "$HERE/stub.py:/stub.py:ro" -v "$OUT:/out" python:3.11-slim-bookworm \
    python3 -u /stub.py /out 5000:silent 5001:half 5002:silent >/dev/null
for _ in $(seq 1 30); do [ -s "$OUT/manifest-digest.txt" ] && break; sleep 0.5; done
test -s "$OUT/manifest-digest.txt"
for m in m1 m2 m3 m4; do
    c=$LIVE_PREFIX-$m
    conf=$(docker exec "$c" cat /etc/docker/daemon.json)
    printf '%s' "$conf" | python3 -c '
import json, sys
conf = json.load(sys.stdin)
conf["insecure-registries"] = sorted(set(conf.get("insecure-registries", [])) | {f"{sys.argv[1]}.31:{n}" for n in (5000, 5001, 5002)})
print(json.dumps(conf))' "$LIVE_SUBNET_PREFIX" >"$OUT/daemon-$m.json"
    docker exec -i "$c" sh -ec 'cat > /etc/docker/daemon.json' <"$OUT/daemon-$m.json"
    docker exec "$c" systemctl reload docker
done
sleep 2
docker exec "$LIVE_PREFIX-m2" docker info --format '{{.RegistryConfig.IndexConfigs}}' | tr ' ' '\n' | grep -c "$LIVE_SUBNET_PREFIX.31" || true
echo "stub up; manifest digest $(cat "$OUT/manifest-digest.txt")"
