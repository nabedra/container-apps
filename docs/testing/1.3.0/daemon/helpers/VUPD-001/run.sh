#!/usr/bin/env bash
# One 1.3.0 manual update and its control. Use a disposable Linux clone.
set -euo pipefail
umask 077
cd "$(git rev-parse --show-toplevel)"
export CHECK_ROOT=$PWD FIX_UPD=$(realpath "$1")
here="$CHECK_ROOT/docs/testing/1.3.0/daemon/helpers/VUPD-001"
old="$CHECK_ROOT/docs/testing/1.2.4/daemon/helpers/VUPD-001/final"
shared="$CHECK_ROOT/docs/testing/1.2.4/daemon/helpers/shared/final"
export LIVE_CPUS=4 LIVE_MEMORY=5g LIVE_DATA_PATH=/var/lib/nca
export FIX_SUBNET=172.31.225
exec 9>/tmp/nca-timed.lock
flock 9
[[ $(git rev-parse HEAD:daemon) == "$(git rev-parse "$(cat "$FIX_UPD/REF"):daemon")" ]]
[[ $(git rev-parse HEAD:sdk/python) == "$(git rev-parse "$(cat "$FIX_UPD/REF"):sdk/python")" ]]
(cd "$FIX_UPD" && sha256sum -c SHA256SUMS)
for mode in main control; do
    export FIX_WORK="$FIX_UPD/live-$mode" OUT="$FIX_UPD/out-$mode"
    export FIX_PREFIX="nca-vupd130-$$-$mode"
    mkdir "$FIX_WORK"
    [[ ! -e "$OUT" ]]
    python3 -I "$here/prepare.py" "$old" "$FIX_WORK" "$mode"
    while ! awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 5; done
    echo "$mode setup at load $(cut -d' ' -f1 /proc/loadavg)"
    trap 'bash "$shared/cluster.sh" down >/dev/null' EXIT
    bash "$FIX_WORK/run.sh" "$mode" >"$FIX_WORK/run.log" 2>&1
    trap - EXIT
    python3 -I "$FIX_WORK/analyze.py" "$OUT" >"$OUT/analysis.json"
    python3 -I "$here/samples.py" "$OUT"
    echo "$mode complete"
done
