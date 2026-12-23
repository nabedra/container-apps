#!/usr/bin/env bash
# VLINK-004 on the commit that ships: the committed check (../run.sh, unchanged), its output moved to
# assets/VLINK-004/final/<mode>/, and app B's CPU counters beside it. EXPECTED.md beside this.
#
#   final/run.sh product BINARY
#   final/run.sh control BINARY
set -uo pipefail
mode=${1:?usage: run.sh product|control BINARY}
binary=${2:?usage: run.sh product|control BINARY}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
A=$ROOT/docs/testing/1.2.5/daemon/evidence/cluster_link/assets/VLINK-004
LOG=$ROOT/.run/final-$mode.log
CPU=$ROOT/.run/cpu-$mode.txt

[ -z "$(git -C "$ROOT" status --porcelain -- "$A/$mode")" ] || { echo "$A/$mode is not clean"; exit 3; }
rm -rf "${A:?}/$mode"        # the first check's assets: tracked, put back below
: >"$CPU"
bash "$HERE/observe_cpu.sh" "$CPU" &
observer=$!
bash "$HERE/../run.sh" "$mode" "$binary" 2>&1 | tee "$LOG"
rc=${PIPESTATUS[0]}
kill "$observer"
mkdir -p "$A/final"
rm -rf "${A:?}/final/$mode"
[ ! -d "$A/$mode" ] || mv "$A/$mode" "$A/final/$mode"
git -C "$ROOT" checkout -q -- "$A/$mode"
mkdir -p "$A/final/$mode"
[ ! -s "$CPU" ] || gzip -9nc "$CPU" >"$A/final/$mode/cpu-b.txt.gz"
# The control's capture holds every packet of a loop that never stops: only its connection attempts are kept.
if [ "$mode" = control ] && [ -f "$A/final/$mode/s1.packets.txt.gz" ]; then
    zcat "$A/final/$mode/s1.packets.txt.gz" | grep -F 'Flags [S]' | gzip -9n >"$A/final/$mode/s1.syn.txt.gz"
    rm "$A/final/$mode/s1.packets.txt.gz"
fi
echo "run.sh $mode: ../run.sh exit $rc; assets in $A/final/$mode"
exit "$rc"
