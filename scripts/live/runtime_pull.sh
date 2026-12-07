#!/usr/bin/env bash
# Runs only in the isolated hosted three-engine test fleet.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
WORK="$ROOT/target/live"
LOG="$WORK/live.log"
ARTIFACTS=${RUNTIME_ARTIFACTS:-"$WORK"}
MODE=${1:-candidate}
LIVE_PREFIX=nca-runtime-review
LIVE_SUBNET_PREFIX=172.31.242
export LIVE_PREFIX LIVE_SUBNET_PREFIX
source "$HERE/lib.sh"
source "$HERE/perf_net_registry.sh"
mkdir -p "$ARTIFACTS"

PROXY_PID=
REGISTRY="$(ctr registry)"
cleanup() {
    if [[ -n "$PROXY_PID" ]]; then kill "$PROXY_PID" 2>/dev/null || true; fi
    for machine in "${MACHINES[@]}"; do
        mx "$machine" journalctl -u nca.service -u docker.service --no-pager \
            >"$ARTIFACTS/$machine-journal.log" 2>&1 || true
    done
    docker rm -f "$REGISTRY" "$(ctr source-image)" >/dev/null 2>&1 || true
    teardown
}
trap cleanup EXIT

LIVE_KEEP=1 bash "$HERE/run.sh" --provision

registry_image=registry:2.8.3
if ! docker pull -q "$registry_image"; then
    docker pull -q "mirror.gcr.io/library/$registry_image"
    docker tag "mirror.gcr.io/library/$registry_image" "$registry_image"
fi
docker run -d --name "$REGISTRY" -p 127.0.0.1::5000 \
    -e REGISTRY_STORAGE_DELETE_ENABLED=true "$registry_image"
backend=$(docker port "$REGISTRY" 5000/tcp)
wait_until 30 'backing registry' curl -fsS "http://$backend/v2/"

registry_port=18088
address="$GATEWAY:$registry_port"
mode_file="$ARTIFACTS/registry.mode"
printf 'healthy\n' >"$mode_file"
python3 "$HERE/runtime_registry.py" "$GATEWAY" "$registry_port" "$backend" "$mode_file" \
    >"$ARTIFACTS/registry.jsonl" 2>"$ARTIFACTS/registry-error.log" &
PROXY_PID=$!
wait_until 30 'test registry proxy' curl -fsS "http://$address/v2/"

fixture() {
    local name=$1 source ref
    source="$(ctr source-image)"
    ref="$(ctr "$name"):1"
    docker create --name "$source" busybox:stable >&2
    printf 'runtime fixture %s\n' "$name" >"$WORK/runtime-image-$name"
    docker cp "$WORK/runtime-image-$name" "$source:/runtime-fixture" >&2
    docker commit "$source" "$ref" >&2
    docker rm "$source" >&2
    push_perf_fixture "$ref" "$backend/$name:1"
}
cached_digest=$(fixture cached)
stall_digest=$(fixture stall)
cached_image="$address/cached@$cached_digest"
stall_image="$address/stall@$stall_digest"

for machine in "${MACHINES[@]}"; do
    config=$(mx "$machine" cat /etc/docker/daemon.json)
    config=$(python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$address" <<<"$config")
    printf '%s\n' "$config" | mx "$machine" tee /etc/docker/daemon.json >/dev/null
    mx "$machine" systemctl restart docker
    wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
    mx "$machine" docker pull "$cached_image"
    mx "$machine" docker image inspect "$cached_image" --format 'pinned_image={{.Id}}'
    if [[ $MODE == cached-outage ]]; then
        mx "$machine" docker pull "$stall_image"
    fi
done
if [[ $MODE == failed-retry ]]; then
    config=$(mx m2 cat /etc/nca/config.json)
    config=$(python3 -c 'import json,sys; c=json.load(sys.stdin); c["start_backoff_max"]={"secs":20,"nanos":0}; c["machine_reconcile_interval"]={"secs":1,"nanos":0}; print(json.dumps(c))' <<<"$config")
    printf '%s\n' "$config" | mx m2 tee /etc/nca/config.json >/dev/null
    mx m2 systemctl restart nca
    wait_until 45 'm2 API restarted with 20s retry cap' nca_on m2 machines list
fi
reconcile_secs=$(mx m2 cat /etc/nca/config.json |
    python3 -c 'import json,sys; d=json.load(sys.stdin)["machine_reconcile_interval"]; print(d["secs"]+d["nanos"]/1e9)')
driver=runtime_pull.py
case "$MODE" in
    cached-outage|failed-retry|runtime-outage) driver=runtime_contracts.py ;;
esac
python3 "$HERE/$driver" "$MODE" "$LIVE_PREFIX" "$cached_image" "$stall_image" \
    "$mode_file" "$ARTIFACTS/registry.jsonl" "$reconcile_secs" "$backend"
