#!/usr/bin/env bash
# REC-015 negative control: the rounds of kind (b) (reboot of a member cut off from every voter) of the same check against a
# daemon built from no-cached-view-at-start.patch, which makes the daemon start without the cached view.
#   ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/REC-015/no-cached-view-at-start.patch ~/nca123/rel/mut-REC-015 468cc045
#   LIVE_PREFIX=nca-bl-rec015 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t4 bash control.sh OUTDIR BOUNDS_JSON SEEDS
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=$(realpath -m "${1:?usage: control.sh OUTDIR BOUNDS_JSON SEEDS}")
BOUNDS=$(realpath "${2:?bounds}")
SEEDS=${3:-2,4,6}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/mut-REC-015}
rm -rf "$OUT"; mkdir -p "$OUT"
bash "$SELF/../REC-016/up.sh" --clean
bash "$SELF/../REC-016/up.sh" "$OUT/up.log" || exit 2
sha256sum "$NCA_BIN" "$HOME/nca123/live-$LIVE_PREFIX/nca" >"$OUT/binary-and-host.txt"
uptime >>"$OUT/binary-and-host.txt"
sleep 45  # the last machine to join restarts its daemon once
python3 "$SELF/setup.py" >"$OUT/setup.log" 2>&1 || { tail -5 "$OUT/setup.log"; exit 2; }
python3 "$SELF/run.py" "$OUT" --bounds "$BOUNDS" --seeds "$SEEDS" --min-rounds 99 --budget-min 0 >"$OUT/stdout.log" 2>&1
echo "exit $?" >>"$OUT/stdout.log"
uptime >>"$OUT/binary-and-host.txt"
