#!/usr/bin/env bash
# VLINK-002 on the commit that ships: ../run.sh, brought to this round (EXPECTED.md here says what differs).
# The check itself is ../check.py and ../relay.py, unchanged.   run.sh main|probe|control BINARY
# Raw output: <clone>/.run/out/<mode>/. Needs nothing else running with the prefix nca-l2.
set -uo pipefail
export FIX_PREFIX=nca-l2 FIX_SUBNET=172.31.182 PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
CHECK=$(dirname "$HERE")
S=$ROOT/docs/testing/1.2.5/daemon/helpers/shared
mode=$1 binary=$2
out=$ROOT/.run/out/$mode
mkdir -p "$out"

~/nca127/bin/quiet wait
for _ in $(seq 30); do [ "$(~/nca127/bin/clusters)" -lt 8 ] && break; sleep 60; done
echo "start $(date -u +%FT%TZ) clusters $(~/nca127/bin/clusters)"
uptime
df -BG /mnt/c | tail -1
sha256sum "$binary"
"$binary" version

# Recording only: the host's load, compile jobs and clusters every 30 s, for the timings.
while true; do
    echo "$(date -u +%FT%TZ) load $(cut -d' ' -f1-3 /proc/loadavg) rustc $(pgrep -xc rustc) clusters $(~/nca127/bin/clusters)"
    sleep 30
done >"$out/host.log" 2>&1 &
sampler=$!

# Recording only: the CPU cap and the throttling of every container the cluster still holds.
throttling() {
    local m
    for m in 1 2 3; do
        echo "== m$m"
        timeout 60 docker exec -i "$FIX_PREFIX-m$m" sh -s <<'MACHINE'
for c in $(docker ps -q); do
    docker inspect -f '{{.Name}} nanocpus={{.HostConfig.NanoCpus}} quota={{.HostConfig.CpuQuota}} period={{.HostConfig.CpuPeriod}}' "$c"
    docker exec "$c" cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat 2>&1 | tr '\n' ' '
    echo
done
MACHINE
    done
}

if bash "$S/cluster.sh" up --binary "$binary" --controllers 3 --workers 0 --token a; then
    eval "$(bash "$S/cluster.sh" env)"
    python3 -B "$CHECK/check.py" "$mode" "$out"
    echo "check.py exit $?"
    throttling >"$out/throttling.txt" 2>&1
    bash "$S/cluster.sh" mx m1 nca version </dev/null
    bash "$S/cluster.sh" cli m1 link list
    bash "$S/observe.sh" "$out/observe" >/dev/null || echo "observe failed"
    cp "$HOME/nca127/live-$FIX_PREFIX/web/web/calls.jsonl" "$out/web.calls.jsonl"
else
    echo "up failed"
fi
cp "$HOME/nca127/live-$FIX_PREFIX/fixture.log" "$out/fixture.log"
bash "$S/cluster.sh" down
kill "$sampler"
echo "end $(date -u +%FT%TZ)"
uptime
