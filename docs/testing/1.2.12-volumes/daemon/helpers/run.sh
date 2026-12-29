#!/usr/bin/env bash
# The checks of the laptop, one after another, each with the lock of the live checks. From a folder in Linux or WSL:
#   run.sh BINARY OUT [--control] [VVOL-005 ...]     default: all five. Exits 1 when one did not end as it must
# With --control BINARY is the release build of 1.2.11, and the build of 8cd695fc1 for VVOL-009. OUT must not exist.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd); binary=$1 out=$2; shift 2; control=() bad=0
[ "${1:-}" != --control ] || { control=(--control); shift; }
[ $# -gt 0 ] || set -- VVOL-005 VVOL-006 VVOL-007 VVOL-008 VVOL-009
mkdir -p "$out"
for id in "$@"; do
  t=$(date +%s)
  flock "${NCA_LIVE_LOCK:-$HOME/nca1212.lock}" python3 -B "$here/$id/check.py" "$binary" "$out/$id${control:+-control}" "${control[@]}" \
    >"$out/$id${control:+-control}.txt" 2>&1 || bad=1
  echo "$id${control:+ control}: $(tail -n 2 "$out/$id${control:+-control}.txt" | head -1) ($(($(date +%s) - t)) s with the wait for the lock)"
done
exit $bad
