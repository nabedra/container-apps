#!/usr/bin/env bash
# Shared three-voter fleet and fourth client/receiver for hosted daemon measurements.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live/perf"
MODE=${1:?supply api or webhook}
case "$MODE" in api|webhook|api-compare) ;; *) exit 2 ;; esac
LOG="$WORK/setup.log"
mkdir -p "$WORK"
: >"$LOG"
export LIVE_PREFIX=nca-review-perf-"$MODE" LIVE_SUBNET_PREFIX=172.31.243 LIVE_CPUS=4 LIVE_MEMORY=4g
source "$HERE/lib.sh"
TOOL_IMAGE=python:3.13.5-slim-bookworm
TOOL_CONTAINER="$LIVE_PREFIX-tool"
TOOL_IP="$LIVE_SUBNET_PREFIX.21"
LIVE_IMAGES=(busybox:stable "$CADDY_IMAGE")

finish() {
    docker rm -f "$TOOL_CONTAINER" >/dev/null 2>&1 || true
    teardown
}
trap finish EXIT

build_machine_image
pull_and_save_images
start_machines
prepare_machines
if ! timeout 90 docker pull "docker.io/library/$TOOL_IMAGE"; then
    timeout 90 docker pull "mirror.gcr.io/library/$TOOL_IMAGE"
    docker tag "mirror.gcr.io/library/$TOOL_IMAGE" "$TOOL_IMAGE"
fi
docker image inspect "$TOOL_IMAGE" --format 'fixture_runner={{json .RepoDigests}}'
printf 'PERF environment Docker=%s containers=3 cpus_per_machine=%s memory_per_machine=%s\n' \
    "$(docker version --format '{{.Server.Version}}')" "$LIVE_CPUS" "$LIVE_MEMORY"
for machine in "${MACHINES[@]}"; do
    mx "$machine" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
admin=$(nca_on m1 init --name perf --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get admin_token)
join=$(nca_on m1 token create --scope join --ttl 15m --max-uses 2 |
    python3 "$HERE/lj.py" get token)
for machine in m2 m3; do
    printf '%s' "$join" | nca_on "$machine" join --peer "$(ip_of m1):7400" \
        --token-stdin --advertise "$(ip_of "$machine"):7400" >>"$LOG"
done
unset join
voters_ready() {
    nca_on m1 cluster status | python3 -c 'import json,sys; v=json.load(sys.stdin); assert v["leader"] and len(v["voters"]) == 3'
}
wait_until 180 "three voters and leader" voters_ready
mx m1 sqlite3 -readonly /var/lib/nca/local.db \
    "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" >"$WORK/ca.pem"
grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem"
export NCA_PERF_ADMIN="$admin"
unset admin

if [[ $MODE == webhook ]]; then
    docker run -d --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -v "$HERE:/suite:ro" "$TOOL_IMAGE" \
        python /suite/perf_webhook.py receiver 8444
    wait_until 30 "receiver accepts requests" curl --fail --silent "http://$TOOL_IP:8444/clock"
    docker exec "$TOOL_CONTAINER" python --version
    python3 "$HERE/perf_webhook.py" client "$(ip_of m1)" "$WORK/ca.pem" "$TOOL_IP:8444"
else
    nca_result=0
    docker run --rm --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -e NCA_PERF_ADMIN -v "$HERE:/suite:ro" \
        -v "$WORK/ca.pem:/fixture-ca.pem:ro" "$TOOL_IMAGE" \
        python /suite/perf_http.py /fixture-ca.pem "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" |
        tee "$WORK/nca-perf.log" || nca_result=$?
    if [[ $MODE == api ]]; then exit "$nca_result"; fi
    unset NCA_PERF_ADMIN
    # A fresh three-server fleet on the same runner, using the same limits and client.
    teardown
    source "$HERE/perf_k3s.sh"
    start_k3s
    first=$(etcd_leader)
    if [[ $first == m1 ]]; then second=m2; else second=m1; fi
    printf 'PERF-008 etcd_leader=%s follower=%s\n' "$first" "$second"
    docker run --rm --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -v "$HERE:/suite:ro" -v "$K3S_CLIENT:/fixture:ro" "$TOOL_IMAGE" \
        python /suite/perf_http.py k3s /fixture/certificate-authority.pem \
        /fixture/client-certificate.pem /fixture/client-key.pem "$(ip_of "$first")" "$(ip_of "$second")" |
        tee "$WORK/k3s-perf.log"
    test "$(etcd_leader)" = "$first"
    python3 "$HERE/perf_http.py" compare "$WORK/nca-perf.log" "$WORK/k3s-perf.log"
    exit "$nca_result"
fi
