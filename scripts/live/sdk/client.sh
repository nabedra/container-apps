#!/usr/bin/env bash
# client.sh [IMAGE]: (re)create the client container of the harness from IMAGE (default python:3.11-slim-trixie)
# against the cluster that up.sh brought up, and start the pieces that live in it: the nca CLI context `live`,
# the webhook receiver and the private-registry entry. up.sh does the same once for the first client; this lets
# wheel-run.sh swap the client for another Python version without touching the machines.
# Only one client container exists at a time (the host rule: three machines, one client, one registry).
set -uo pipefail
# shellcheck source=scripts/live/sdk/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
[ -s "$ENV_FILE" ] || { echo "client.sh: no $ENV_FILE; run up.sh first" >&2; exit 2; }
image=${1:-$CLIENT_IMAGE}
die() { printf 'client.sh: %s\n' "$*" >&2; exit 1; }
envval() { sed -n "s/^$1=//p" "$ENV_FILE" | head -1; }
key=$(envval NCA_API_KEY)
private_pass=$(envval NCA_LIVE_PRIVATE_PASSWORD)
d=$WORK/pki
[ -n "$key" ] && [ -d "$d/proxy" ] || die "the env file or the PKI of up.sh is missing"

docker rm -f "$(ctr client)" >/dev/null 2>&1 || true
docker run -d --name "$(ctr client)" --network "$LIVE_NET" --ip "$CLIENT_IP" --cpus 1 --memory 1g \
	-v "$ROOT/sdk/python:/sdk:ro" -v "$SDKH:/harness:ro" -e PYTHONDONTWRITEBYTECODE=1 \
	"$image" sleep infinity >/dev/null || die "client container from $image"
docker cp "$NCA_BIN" "$(ctr client):/usr/local/bin/nca" >/dev/null || die "nca into the client"
docker exec "$(ctr client)" mkdir -p /tmp/work/home
docker cp "$d/proxy" "$(ctr client):/tmp/pki-proxy" >/dev/null && docker cp "$d/hook" "$(ctr client):/tmp/pki-hook" >/dev/null || die "pki into the client"
printf '%s\n' "$key" | docker exec -i -e HOME=/tmp/work/home "$(ctr client)" nca context add live --endpoint "$(ip_of m1):7400" --api-key-stdin >/dev/null || die "context add"
docker exec -d "$(ctr client)" python3 /harness/hook_recv.py 8443 /tmp/pki-hook /tmp/work/deliveries.ndjson
docker exec -d "$(ctr client)" python3 /harness/authregistry.py "$REG_IP" "$REG_PORT" "$PRIVATE_PORT" w2user "$private_pass"
echo "client: $(docker exec "$(ctr client)" python3 --version) from $image"
