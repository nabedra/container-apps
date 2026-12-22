#!/usr/bin/env bash
# VLINK-002: one cluster of 3 controllers linked with a token of scope admin, the check of one mode,
# the snapshot, and removal of everything.   run.sh main|probe|control BINARY
# Raw output: <clone>/.run/out/<mode>/. Needs nothing else running with the prefix nca-l2.
set -uo pipefail
export FIX_PREFIX=nca-l2 FIX_SUBNET=172.31.182 PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
S=$ROOT/docs/testing/1.2.5/daemon/helpers/shared
mode=$1 binary=$2
out=$ROOT/.run/out/$mode
mkdir -p "$out"

~/nca127/bin/quiet wait
for _ in $(seq 20); do [ "$(~/nca127/bin/clusters)" -lt 10 ] && break; sleep 60; done
echo "start $(date -u +%FT%TZ) clusters $(~/nca127/bin/clusters)"
uptime
sha256sum "$binary"
"$binary" version

if bash "$S/cluster.sh" up --binary "$binary" --controllers 3 --workers 0 --token a; then
    eval "$(bash "$S/cluster.sh" env)"
    python3 -B "$HERE/check.py" "$mode" "$out"
    echo "check.py exit $?"
    bash "$S/cluster.sh" mx m1 nca version </dev/null
    bash "$S/cluster.sh" cli m1 link list
    bash "$S/observe.sh" "$out/observe" >/dev/null || echo "observe failed"
    cp "$HOME/nca127/live-$FIX_PREFIX/web/web/calls.jsonl" "$out/web.calls.jsonl"
else
    echo "up failed"
fi
cp "$HOME/nca127/live-$FIX_PREFIX/fixture.log" "$out/fixture.log"
bash "$S/cluster.sh" down
echo "end $(date -u +%FT%TZ)"
uptime
