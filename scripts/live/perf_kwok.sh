#!/usr/bin/env bash
# Real k3s scheduler with synthetic nodes, sequentially after the nca placement fixture.
set -euo pipefail

NCA_PLACEMENT_LOG=${1:?provide the paired nca placement log}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live/perf-kwok"
export LIVE_PREFIX=nca-review-perf-kwok LIVE_SUBNET_PREFIX=172.31.243 LIVE_CPUS=4 LIVE_MEMORY=4g
export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
LOG="$WORK/setup.log"
mkdir -p "$WORK" "$PERF_ARTIFACTS"
: >"$LOG"
source "$HERE/lib.sh"
source "$HERE/perf_k3s.sh"
finish() {
    if [[ -n ${K3S_CLIENT:-} ]]; then rm -f -- "$K3S_CLIENT"/*.pem; fi
    teardown
}
trap finish EXIT
build_machine_image
MACHINES=(m1)
start_k3s agents
KWOK_RELEASE=v0.7.0
for asset in kwok.yaml stage-fast.yaml; do
    curl --fail --silent --show-error --location --retry 3 --max-time 60 \
        "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_RELEASE/$asset" -o "$WORK/$asset"
    mx m1 k3s kubectl apply -f - <"$WORK/$asset"
done
mx m1 k3s kubectl -n kube-system rollout status deployment/kwok-controller --timeout=120s
pin=$(mx m1 k3s kubectl -n kube-system get deployment kwok-controller -o=jsonpath='{.spec.template.spec.containers[0].image}')
[[ $pin == *":$KWOK_RELEASE" ]]
printf 'PERF-013 pinned_kwok_image=%s\n' "$pin"
python3 "$HERE/perf_kwok.py" "$(ip_of m1)" "$K3S_CLIENT" "$NCA_PLACEMENT_LOG"