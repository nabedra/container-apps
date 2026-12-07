#!/usr/bin/env bash
# Run one pinned k3s comparator in a fresh hosted fleet.
set -euo pipefail

MODE=${1:?supply failover, jobs or cron}
case "$MODE" in failover|jobs|cron) ;; *) exit 2 ;; esac
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live/kube-$MODE"
export LIVE_PREFIX=nca-review-kube-"$MODE" LIVE_SUBNET_PREFIX=172.31.243 LIVE_CPUS=4 LIVE_MEMORY=4g
export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
mkdir -p "$WORK" "$PERF_ARTIFACTS"
LOG="$WORK/setup.log"
: >"$LOG"
source "$HERE/lib.sh"
source "$HERE/perf_k3s.sh"
finish() {
    if [[ -n ${K3S_CLIENT:-} ]]; then rm -f -- "$K3S_CLIENT"/*.pem; fi
    teardown
}
trap finish EXIT
build_machine_image
shape=agents
if [[ $MODE == failover ]]; then shape=etcd; fi
start_k3s "$shape"
if ! timeout 90 docker pull docker.io/library/busybox:stable; then
    timeout 90 docker pull mirror.gcr.io/library/busybox:stable
    docker tag mirror.gcr.io/library/busybox:stable busybox:stable
fi
image=$(docker image inspect busybox:stable --format '{{index .RepoDigests 0}}')
[[ $image =~ @sha256:[a-f0-9]{64}$ ]]
printf 'PERF comparison fixture image=%s\n' "$image"
hosts=()
for machine in "${MACHINES[@]}"; do
    mx "$machine" k3s crictl pull "$image"
    mx "$machine" k3s crictl inspecti "$image" | python3 -c \
        'import json,sys; print("cached_image=" + json.load(sys.stdin)["status"]["id"])'
    hosts+=("$(ip_of "$machine")")
done
if [[ $MODE == failover ]]; then
    python3 "$HERE/perf_kube_failover.py" "$K3S_CLIENT" "$image" "${hosts[@]}"
else
    python3 "$HERE/perf_kube_batch.py" "$MODE" "${hosts[0]}" "$K3S_CLIENT" "$image"
fi