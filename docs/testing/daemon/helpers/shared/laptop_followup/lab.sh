#!/usr/bin/env bash
set -euo pipefail
umask 077

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../../../.." && pwd)
binary=$(realpath "${1:?release executable}")
WORK=$(realpath -m "${2:?private fixture directory}")
mkdir -p "$WORK"
export LIVE_PREFIX=nca-follow-perf LIVE_SUBNET_PREFIX=172.31.234 LIVE_CPUS=4 LIVE_MEMORY=4g
export NCA_BIN="$binary"
LOG="$WORK/setup.log"
source <(sed 's/\r$//' "$repo/scripts/live/lib.sh")
LIVE_IMAGE=nca-review-perf-rollout-machine:1
if [[ ${3:-start} == stop ]]; then
    docker rm -f "$LIVE_PREFIX-registry" >/dev/null 2>&1 || true
    teardown
    exit 0
fi
for machine in "${MACHINES[@]}"; do
    if docker inspect "$(ctr "$machine")" >/dev/null 2>&1; then
        printf 'fixture prefix in use: %s\n' "$(ctr "$machine")" >&2
        exit 1
    fi
done
date -u +%FT%TZ >"$WORK/setup-start-utc"
sha256sum "$binary" >"$WORK/binary.sha256"
pull_and_save_images
start_machines
prepare_machines
source <(sed 's/\r$//' "$repo/scripts/live/perf_net_registry.sh")
start_perf_registry_host
busybox=$(push_perf_fixture busybox:stable "$PERF_REGISTRY_BIND/busybox:warm")
nginx=$(push_perf_fixture nginx:stable-alpine "$PERF_REGISTRY_BIND/nginx:warm")
printf '%s\n' "$PERF_REGISTRY_HOST:5000/busybox@$busybox" >"$WORK/busybox"
printf '%s\n' "$PERF_REGISTRY_HOST:5000/nginx@$nginx" >"$WORK/nginx"
prime_perf_registry "$(cat "$WORK/busybox")" "$(cat "$WORK/nginx")"
docker stop "$PERF_REGISTRY" >>"$LOG"
for machine in "${MACHINES[@]}"; do
    mx "$machine" nca install >>"$LOG" 2>&1
    wait_until 45 "daemon socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
json_field() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
nca_on m1 init --name followup --advertise "$(ip_of m1):7400" | json_field admin_token >"$WORK/admin"
join=$(nca_on m1 token create --scope join --ttl 10m --max-uses 2 | json_field token)
for machine in m2 m3; do
    printf '%s' "$join" | nca_on "$machine" join --peer "$(ip_of m1):7400" \
        --token-stdin --advertise "$(ip_of "$machine"):7400" >"$WORK/$machine-join.json"
done
unset join
cluster_ready() {
    nca_on m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); assert s["leader"] and len(s["voters"]) == 3'
}
wait_until 120 'three voters with a leader' cluster_ready
mx m1 sqlite3 -readonly /var/lib/nca/local.db \
    "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" >"$WORK/ca.pem"
grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem"
nca_on m1 cluster status >"$WORK/status.json"
date -u +%FT%TZ >"$WORK/setup-end-utc"
printf 'Ready with release %s and private state in %s\n' "$(cut -d' ' -f1 "$WORK/binary.sha256")" "$WORK"
