#!/usr/bin/env bash
# REC-016 negative control: run 1 (reboot of M under the voter cut) of the same check against a daemon built from
# stateful-start-from-cached-view.patch, which starts a stateful instance from the cached view without waiting for a voter.
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/REC-016/stateful-start-from-cached-view.patch ~/nca123/rel/mut-REC-016 4d75c7d5
#   LIVE_PREFIX=nca-bl-rec016 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 bash control.sh OUTDIR
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=$(realpath -m "${1:?usage: control.sh OUTDIR}")
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-REC-016}   # the product binary for the rerun of run 1: NCA_BIN=~/nca123/rel/nca-4d75c7d5
rm -rf "$OUT"; mkdir -p "$OUT"
bash "$SELF/up.sh" --clean
bash "$SELF/up.sh" "$OUT/up.log" || exit 2
sha256sum "$NCA_BIN" "$HOME/nca123/live-$LIVE_PREFIX/nca" >"$OUT/binary-and-host.txt"
uptime >>"$OUT/binary-and-host.txt"
sleep 45  # the last machine to join restarts its daemon once; deploy only when it has settled
python3 "$SELF/setup.py" >"$OUT/setup.log" 2>&1 || { tail -5 "$OUT/setup.log"; exit 2; }
python3 "$SELF/run.py" "$OUT" --phases p1 >"$OUT/stdout.log" 2>&1
echo "exit $?" >>"$OUT/stdout.log"
uptime >>"$OUT/binary-and-host.txt"
