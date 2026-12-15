#!/usr/bin/env bash
# FT-015 negative control: the same check against a daemon built from unconfirmed-view-removes-all.patch.
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/FT-015/unconfirmed-view-removes-all.patch ~/nca123/rel/mut-FT-015
#   LIVE_PREFIX=nca-bl-ft015 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t13 bash control.sh OUTDIR
# A short run of phase 2 only: both workers cut off from every voter for 120 s, each worker's daemon restarted once
# (at 40 s and 70 s). The patched daemon plans from "no allocation is active" while its view is not yet confirmed
# by a voter in this run of the daemon, so a restart during the cut makes it remove its containers.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=$(realpath -m "${1:?usage: control.sh OUTDIR}")
export NCA_BIN=$HOME/nca123/rel/mut-FT-015
rm -rf "$OUT"; mkdir -p "$OUT"
bash "$SELF/up.sh" --clean
bash "$SELF/up.sh" "$OUT/up.log" || exit 2
sha256sum "$NCA_BIN" "$HOME/nca123/live-$LIVE_PREFIX/nca" >"$OUT/binary-and-host.txt"
uptime >>"$OUT/binary-and-host.txt"
sleep 45  # the last machine to join restarts its daemon once; deploy only when it has settled
python3 "$SELF/setup.py" >"$OUT/setup.log" 2>&1 || { tail -5 "$OUT/setup.log"; exit 2; }
python3 "$SELF/run.py" "$OUT" --phases p2 --outage 120 --restarts 40,70 --probe-offsets 20,100 --baseline 30 --settle 20 --ready-timeout 120 >"$OUT/stdout.log" 2>&1
echo "exit $?" >>"$OUT/stdout.log"
uptime >>"$OUT/binary-and-host.txt"
