#!/usr/bin/env bash
# A dry start on a free GitHub runner (record.yml), with the binary that it built: 4 CPUs, 16 GB. No attempt, and it judges nothing.
#   runner.sh parts LETTERS       the cases of VROLL-005 once each, with a full minute before each deploy
#   runner.sh first               the control of VROLL-005 (b, e, i), for a build with VROLL-003/control.patch
#   runner.sh second              the control of VROLL-002 (a), for a build with one of its two patches
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
export NCA_BIN=$root/daemon/target/release/nca PYTHONDONTWRITEBYTECODE=1 PATH=$PATH:/usr/sbin
mkdir -p "$RECORD_OUT"
sha256sum "$NCA_BIN" | cut -c1-16
while sleep 10; do echo "$(date -u +%T) $(cat /proc/loadavg) $(grep '^cpu ' /proc/stat)" >>"$RECORD_OUT/load.log"; done &
watch=$!
case $1 in
parts) TRY=1 DEPLOYS=1 STABLE=62 AFTER=${AFTER:-60} bash "$here/../VROLL5A-1/part.sh" "$2" ;;
first) bash "$root/docs/testing/1.3.0-rollouts/daemon/helpers/VROLL-005/run.sh" "$NCA_BIN" "$RECORD_OUT/control" control ;;
second) bash "$root/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh" "$NCA_BIN" "$RECORD_OUT/control" control ;;
esac
code=$?
kill "$watch"
gzip -f "$RECORD_OUT"/*/*.jsonl 2>/dev/null
echo "$* ended with $code"
[ "$1" = parts ] || exit "$code"
