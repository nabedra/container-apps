#!/usr/bin/env bash
set -euo pipefail
umask 077
mode=${1:?mode ingress or scale}
export NCA_BIN=${2:?release executable}
attempt=${3:?number}
cap=${4:-1775}
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../../../.." && pwd)
base=${NCA_PERF_RUN_ROOT:-"$repo/target/laptop-performance"}
record=
case "$mode" in
    ingress) record=PERF-018; subnet=172.31.238 ;;
    scale)
        record=PERF-012
        subnet=172.31.239
        export PERF_COMPARE_WORKLOADS=1 PERF_LOCAL_WORKLOAD_REGISTRY=1 PERF_SKIP_WORKLOAD_COMPARATOR=0
        ;;
    *) exit 2 ;;
esac
export LIVE_SUBNET_PREFIX="$subnet"
export LIVE_PREFIX=nca-dec07-local-"$mode"
export PERF_NODES=3
if [[ $mode == scale ]]; then export NCA_PERF_SCALE_K3S_PREFIX="$LIVE_PREFIX"; fi
root="$base/$record-attempt-$attempt"
export PERF_ARTIFACTS="$root/artifacts"
export PERF_WORK="$root/work"
stage="$root/stage"
mkdir -p "$base"
mkdir "$root"
mkdir -p "$stage/scripts/live" "$PERF_ARTIFACTS" "$PERF_WORK"
rsync -a "$repo/scripts/live/" "$stage/scripts/live/"
find "$stage/scripts/live" -maxdepth 1 -type f \( -name '*.sh' -o -name '*.py' -o -name 'Dockerfile*' \) \
    -exec sed -i 's/\r$//' {} +
test -x "$NCA_BIN"
for machine in m1 m2 m3; do
    if docker container inspect "$LIVE_PREFIX-$machine" >/dev/null 2>&1; then
        printf 'fixture prefix in use: %s\n' "$LIVE_PREFIX" >&2
        exit 1
    fi
done
{
    printf 'start=%s cap_s=%s record=%s attempt=%s\n' "$(date -u +%FT%TZ)" "$cap" "$record" "$attempt"
    printf 'workload=%s source=%s\n' "$mode" "$repo"
    sha256sum "$NCA_BIN" "$stage/scripts/live/"{perf_fleet.sh,perf_workloads.py,perf_kube_workloads.py,perf_k3s.sh,perf_network.py,perf_net_registry.sh,perf_cluster.py,lib.sh}
    "$NCA_BIN" version
    uname -r
    lscpu | awk -F: '$1=="CPU(s)" || $1=="Model name" || $1=="Core(s) per socket" {print}'
    sysctl fs.inotify.max_user_instances
    docker ps --format 'at_preflight={{.Names}} {{.Status}}'
    printf 'WSL pre-run vmstat\n'
    vmstat 1 4
} >"$root/provenance.log"
monitor=
cleanup_monitor() {
    if [[ -n $monitor ]]; then
        kill "$monitor" 2>/dev/null || true
        wait "$monitor" 2>/dev/null || true
    fi
}
trap cleanup_monitor EXIT
vmstat 5 >"$root/vmstat.log" &
monitor=$!
status=0
{
    printf 'started=%s\n' "$(date -u +%FT%TZ)"
    /usr/bin/time -p timeout -k 15 "$cap" bash "$stage/scripts/live/perf_fleet.sh" "$mode" || status=$?
    printf 'end=%s exit=%s\n' "$(date -u +%FT%TZ)" "$status"
} >"$root/test.log" 2>&1
printf '%s attempt=%s exit=%s log=%s\n' "$record" "$attempt" "$status" "$root/test.log"
exit "$status"

