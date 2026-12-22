#!/usr/bin/env bash
# VLINK-004: the owner can cut a link off at any time. What is expected: EXPECTED.md beside this.
#
#   run.sh product BINARY     the four scenarios and the SDK removal
#   run.sh control BINARY     the negative control build: scenario 1 only
#
# Needs the machine images of the live tooling on the host. Raw output goes to $FIX_WORK/out; the
# files kept as evidence are copied to evidence/cluster_link/assets/VLINK-004/<mode>/.
set -euo pipefail
mode=${1:?usage: run.sh product|control BINARY}
binary=$(realpath "${2:?usage: run.sh product|control BINARY}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export FIX_PREFIX=nca-l4 FIX_SUBNET=172.31.184 FIX_OUT=172.31.194 PYTHONDONTWRITEBYTECODE=1
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
C="bash $HERE/../shared/cluster.sh"
OUT=$FIX_WORK/check-$mode
rm -rf "$OUT"
mkdir -p "$OUT"

"$HOME/nca127/bin/quiet" wait
for i in $(seq 20); do
    n=$("$HOME/nca127/bin/clusters")
    [ "$n" -lt 10 ] && break
    echo "$n clusters up, waiting ($i)"
    sleep 60
done
echo "clusters up before mine: $("$HOME/nca127/bin/clusters")"
uptime
df -BG /mnt/c | tail -1
sha256sum "$binary"
"$binary" version

trap '$C down || true' EXIT
rc=0
python3 -I -B "$HERE/check.py" "$mode" "$binary" "$OUT" || rc=$?
echo "check.py exit $rc"
exit "$rc"
