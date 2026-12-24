#!/usr/bin/env bash
# VTLS-002 on a live cluster of 3 machine containers, all controllers and ingress.
#   run.sh NCA_BINARY OUT_DIR
# Exits with judge.py's answer: 0 only if all six sentences held. It needs the two shared fixtures
# (../shared/acme of 1.2.6, docs/testing/1.2.5/daemon/helpers/shared) and the images that
# scripts/run/images.sh puts on a test machine. About 30 minutes.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
export PYTHONDONTWRITEBYTECODE=1
export FIX_PREFIX=${FIX_PREFIX:-nca-128v2} FIX_SUBNET=${FIX_SUBNET:-172.31.222}
export FIX_WORK=${FIX_WORK:-$HOME/nca128/work-$FIX_PREFIX}
export FIX_SHARED=$root/docs/testing/1.2.5/daemon/helpers/shared
export ACME_PREFIX=$FIX_PREFIX-acme ACME_LIFETIME=${ACME_LIFETIME:-360}
fixture=$FIX_SHARED/cluster.sh
domains=(a.nca.test b.nca.test)
keys=$FIX_WORK/keys
# shellcheck source=/dev/null
source "$here/../shared/acme/fixture.sh"

say() { printf '%s %s\n' "$(date -u +%T)" "$*"; }
pids=()
cleanup() {
    kill "${pids[@]}" 2>/dev/null || true
    bash "$here/redact.sh" "$out" || true
    docker rm -f "$FIX_PREFIX-tap" >/dev/null 2>&1 || true
    acme_stop
    bash "$fixture" down >/dev/null 2>&1 || true
    rm -rf "$keys"
}
trap cleanup EXIT
rm -rf "$out"/*
mkdir -p "$FIX_WORK" "$out/logs" "$out/tap"

say "cluster: 3 controllers, all ingress"
bash "$fixture" up --binary "$binary" --controllers 3 --workers 0 --ingress "m2 m3"
eval "$(bash "$fixture" env)"

say "authority, DNS and the tap"
acme_start "$FIX_PREFIX-net" "$FIX_SUBNET.41" "$FIX_SUBNET.40" "$FIX_WORK/acme"
export ACME_GATE_IP=$FIX_SUBNET.41
tap=$FIX_SUBNET.42
bash "$here/tapcert.sh" "$out/tap" "$tap"
cp "$FIX_WORK/acme/ca.pem" "$out/tap/upstream.pem"
docker run -d --name "$FIX_PREFIX-tap" --network "$FIX_PREFIX-net" --ip "$tap" --user "$(id -u):$(id -g)" \
    -v "$here/tap.py:/tap.py:ro" -v "$out:/run-dir" -e PYTHONDONTWRITEBYTECODE=1 "$ACME_PYTHON_IMAGE" \
    python3 -u -I /tap.py --listen 0.0.0.0:14100 --cert /run-dir/tap/tap.pem --key /run-dir/tap/tap.key \
    --upstream "https://$ACME_GATE_IP:14000" --upstream-ca /run-dir/tap/upstream.pem --state /run-dir >/dev/null
ips=("$FIX_SUBNET.11" "$FIX_SUBNET.12" "$FIX_SUBNET.13")
for d in "${domains[@]}"; do acme_dns "$d" A "${ips[@]}"; done
python3 "$here/cluster.py" configure "https://$tap:14100/dir" "$out/tap/ca.pem"

say "the visitor: 5 new connections a second to each machine for each domain"
targets=()
for i in 1 2 3; do targets+=(--target "m$i=${ips[i - 1]}:443"); done
python3 "$here/client.py" --cafile "$FIX_WORK/acme/issuer-root.pem" --out "$out/handshakes.jsonl" \
    "${targets[@]}" --domain "${domains[0]}" --domain "${domains[1]}" &
client=$!
pids+=("$client")

say "deploy"
python3 "$here/cluster.py" deploy "${domains[@]}"
if [ -n "${VTLS002_SMOKE:-}" ]; then
    # Every part once, to see that the fixture comes up and each observation finds its field. No sentence
    # is judged.
    smoke=0
    bash "$here/smoke.sh" "$out" || smoke=1
else
    python3 "$here/scenario.py" --dir "$out" --adapter "python3 $here/cluster.py" --lifetime "$ACME_LIFETIME" \
        --domain "${domains[0]}" --domain "${domains[1]}" --machine m1 --machine m2 --machine m3
fi
kill "$client"
sleep 6

say "collect"
python3 "$here/cluster.py" collect "$out" "$keys" || say "collecting failed"
acme_log --json >"$out/logs/authority-by-domain.json" || true
acme_log >"$out/authority-by-domain.txt" || true
cp "$FIX_WORK/acme/pebble.log" "$out/logs/pebble.txt" 2>/dev/null || true
docker logs "$FIX_PREFIX-tap" >"$out/logs/tap.txt" 2>&1 || true

if [ -n "${VTLS002_SMOKE:-}" ]; then
    python3 "$here/keys.py" "$out/logs" "$keys"
    exit "$smoke"
fi
say "judge"
rc=0
python3 "$here/judge.py" "$out" "$keys" | tee "$out/judged.txt" || rc=$?
exit "$rc"
