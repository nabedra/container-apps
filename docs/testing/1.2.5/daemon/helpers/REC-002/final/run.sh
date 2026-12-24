#!/usr/bin/env bash
# REC-002 on the commit that ships. A copy of ../run.sh: the paths are one level deeper, and it
# waits while eight clusters or more are up (the limit of this round). Run with `bash -l`.
#
#   run.sh product OUT_DIR BINARY PATCH_BINARY            fresh cluster, baseline, step 1, step 2
#   run.sh control OUT_DIR BINARY CONTROL_BINARY          fresh cluster, baseline, step 2 with the control
#   run.sh down
#
# The cluster is the shared fixture's (three controllers, no link). It stays up after a run.
set -euo pipefail
export FIX_PREFIX=${FIX_PREFIX:-nca-o7} FIX_SUBNET=${FIX_SUBNET:-172.31.168} PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SHARED=$HERE/../../shared
mode=${1:?product|control|down}
if [ "$mode" = down ]; then exec bash "$SHARED/cluster.sh" down; fi
OUT=$(realpath -m "${2:?out dir}")
BINARY=$(realpath "${3:?binary under test}")
NEXT=$(realpath "${4:?patch or control binary}")
mkdir -p "$OUT"

# Wait while eight clusters or more are up (at most 30 minutes).
for _ in $(seq 30); do
    [ "$("$HOME/nca127/bin/clusters")" -lt 8 ] && break
    sleep 60
done
"$HOME/nca127/bin/quiet" wait
{ date -u +%FT%TZ; uptime; echo "clusters up: $("$HOME/nca127/bin/clusters")"; } | tee "$OUT/uptime.txt"

bash "$SHARED/cluster.sh" up --binary "$BINARY" --controllers 3 --workers 0 2>&1 | tee "$OUT/up.log"
eval "$(bash "$SHARED/cluster.sh" env)"

steps=1,2
[ "$mode" = control ] && steps=2
rc=0
python3 -u "$HERE/check.py" "$OUT" --patch-bin "$NEXT" --steps "$steps" 2>&1 | tee "$OUT/check.log" || rc=$?
{ echo "check exit $rc"; date -u +%FT%TZ; uptime; } | tee -a "$OUT/uptime.txt"
exit "$rc"
