#!/usr/bin/env bash
# SEC-036 live run. Usage: run.sh OUT [product|mutant|controlA]
#   run.sh OUT controlA       the same cluster with the old binary (NCA_BIN), setup and pass 1 for the four credentials of finding A only
#   export LIVE_PREFIX=nca-bl-sec036 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t4 NCA_BIN=/home/dev/nca123/rel/nca-d93679da
#   bash run.sh OUT           a fresh six-machine cluster, then setup, pass1, positive, remove, pass2, final and the impostors
#   bash run.sh OUT mutant    the same cluster with the mutant binary (NCA_BIN), then setup and pass1 only: the matrix must fail
# The cluster is removed by the caller: bash up.sh --clean. Keys and certificates of the run live in
# $LIVE_WORK/sec036-private (mode 0700) and are removed by --clean; nothing in OUT holds a key or a token.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec036} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.245} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export SEC036_OUT=${1:?usage: run.sh OUT [product|mutant]}
MODE=${2:-product}
mkdir -p "$SEC036_OUT"
LOG="$SEC036_OUT/run.log"
echo "# mode $MODE; binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); load average at the start $(cut -d' ' -f1-3 /proc/loadavg)" >"$LOG"
bash "$HERE/up.sh" "$SEC036_OUT/up.log" >>"$LOG" 2>&1 || { echo "# up.sh failed" >>"$LOG"; tail -3 "$SEC036_OUT/up.log"; exit 2; }
cd "$HERE"
if [ "$MODE" = controlA ]; then
    # the second control: the old binary, setup and only the four credentials of finding A in pass 1
    export SEC036_ONLY=A
    for p in setup pass1; do python3 matrix.py $p >>"$LOG" 2>&1; done
elif [ "$MODE" = mutant ]; then
    for p in setup pass1; do python3 matrix.py $p >>"$LOG" 2>&1; done
else
    for p in setup pass1 v3 positive remove pass2 forced final; do python3 matrix.py $p >>"$LOG" 2>&1; done
    python3 impostors.py all >>"$LOG" 2>&1
fi
echo "# load average at the end $(cut -d' ' -f1-3 /proc/loadavg)" >>"$LOG"
grep -c '^HOLDS' "$LOG" | sed 's/^/HOLDS lines: /'
grep -c '^FAILS' "$LOG" | sed 's/^/FAILS lines: /'
grep '^FAILS' "$LOG" | cut -c1-260
