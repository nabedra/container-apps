#!/usr/bin/env bash
# Two ordinary paired benchmark workflows on exclusive disposable machine containers.
set -euo pipefail
umask 077
orchestrator_start=$(date -u +%FT%T.%NZ)

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../../../.." && pwd)
mode=${1:?startup or dns}
export NCA_BIN
NCA_BIN=$(realpath "${2:?exact release executable}")
root=$(realpath -m "${3:?private attempt directory}")
export PERF_K3S_ASSETS
PERF_K3S_ASSETS=$(realpath "${4:?cached k3s assets directory}")
case "$mode" in
    startup)
        record=PERF-011
        export PERF_COMPARE_WORKLOADS=1 PERF_LOCAL_WORKLOAD_REGISTRY=1
        export LIVE_SUBNET_PREFIX=172.31.231
        ;;
    dns)
        record=PERF-017
        export PERF_COMPARE_NETWORK=1
        export LIVE_SUBNET_PREFIX=172.31.233
        ;;
    *) exit 2 ;;
esac
export LIVE_PREFIX=nca-follow-timing-"$mode"
export PERF_ARTIFACTS="$root/artifacts" PERF_WORK="$root/work"
export PYTHONDONTWRITEBYTECODE=1
if [[ -f $root/provenance.log ]]; then
    printf 'Choose an unused attempt directory: %s\n' "$root" >&2
    exit 2
fi
stage="$root/stage/scripts/live"
mkdir -p "$stage" "$PERF_ARTIFACTS" "$PERF_WORK"
printf '%s\n' "$orchestrator_start" >"$root/orchestrator-start-utc"
rsync -a "$repo/scripts/live/" "$stage/"
find "$stage" -maxdepth 1 -type f \( -name '*.sh' -o -name '*.py' -o -name 'Dockerfile*' \) \
    -exec sed -i 's/\r$//' {} +
if docker ps -a --format '{{.Names}}' | grep -q "^$LIVE_PREFIX-"; then
    printf 'Dedicated timing fixture prefix already in use: %s\n' "$LIVE_PREFIX" >&2
    exit 2
fi

other_workloads() {
    docker ps --format '{{.Names}}' | awk -v owner="$LIVE_PREFIX-" \
        'index($0,owner)!=1 && $0 !~ /^buildx_buildkit_/ {print}'
}
{
    printf 'record=%s mode=%s preflight=%s\n' "$record" "$mode" "$(date -u +%FT%TZ)"
    sha256sum "$NCA_BIN" "$stage"/{perf_fleet.sh,perf_workloads.py,perf_k3s.sh,perf_kube_workloads.py,perf_network.py,perf_swarm.py,perf_kube_dns.py,Dockerfile.perf-network,lib.sh}
    "$NCA_BIN" version
    docker version --format 'outer_engine={{.Server.Version}}'
    uname -r
    lscpu | awk -F: '$1=="CPU(s)" || $1=="Model name" || $1=="Core(s) per socket" {print}'
    sysctl fs.inotify.max_user_instances
    docker ps --format 'running_at_preflight={{.Names}}'
    docker stats --no-stream --format 'preflight_load={{.Name}} {{.CPUPerc}} {{.MemUsage}}'
    vmstat 1 4
} >"$root/provenance.log"
overlap=$(other_workloads)
if [[ -n $overlap ]]; then
    printf 'unrelated running containers:\n%s\n' "$overlap" >>"$root/provenance.log"
    exit 3
fi
vmstat 5 >"$root/vmstat.log" &
vmstat_pid=$!
(
    while true; do
        overlap=$(other_workloads)
        if [[ -n $overlap ]]; then
            printf '%s\n%s\n' "$(date -u +%FT%TZ)" "$overlap" >>"$root/overlap.log"
        fi
        sleep 15
    done
) &
overlap_pid=$!
trap 'kill "$vmstat_pid" "$overlap_pid" 2>/dev/null || true' EXIT
date -u +%FT%T.%NZ >"$root/driver-start-utc"
status=0
python3 "$repo/scripts/testing/run_with_ledger_budget.py" --cap-s 1795 "$record" -- \
    bash "$stage/perf_fleet.sh" "$mode" >"$root/test.log" 2>&1 || status=$?
date -u +%FT%T.%NZ >"$root/driver-end-utc"
printf 'driver_status=%s\n' "$status" >>"$root/provenance.log"
docker ps --format 'running_at_end={{.Names}}' >>"$root/provenance.log"
if [[ -s $root/overlap.log ]]; then
    printf 'overlap_detected=true\n' >>"$root/provenance.log"
fi
date -u +%FT%T.%NZ >"$root/orchestrator-end-utc"
printf '%s exit=%s log=%s\n' "$record" "$status" "$root/test.log"
exit "$status"
