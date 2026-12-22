#!/usr/bin/env bash
# COR-007 on 1.2.5. Usage: run.sh BINARY OUTDIR      (read EXPECTED.md first)
# Brings up one bare machine of the shared fixture, runs check.py, removes everything again.
# FIX_PREFIX and FIX_SUBNET choose the cluster (default nca-o3, 172.31.164).
set -euo pipefail
binary=$1
out=$(realpath -m "$2")
here=$(cd "$(dirname "$0")" && pwd)
shared=$here/../shared
export FIX_PREFIX=${FIX_PREFIX:-nca-o3} FIX_SUBNET=${FIX_SUBNET:-172.31.164} PYTHONDONTWRITEBYTECODE=1
export FIX_WORK=${FIX_WORK:-$HOME/nca127/live-$FIX_PREFIX}

# A timed check of someone else holds the laptop; wait while 9 or more clusters are up (at most 30 min).
~/nca127/bin/quiet wait
for _ in $(seq 30); do
    n=$(~/nca127/bin/clusters)
    echo "clusters up: $n; $(uptime)"
    [ "$n" -lt 9 ] && break
    sleep 60
done
~/nca127/bin/quiet wait

trap 'bash "$shared/cluster.sh" down' EXIT
bash "$shared/cluster.sh" machines 1 --binary "$binary"
python3 "$here/check.py" "$out"
