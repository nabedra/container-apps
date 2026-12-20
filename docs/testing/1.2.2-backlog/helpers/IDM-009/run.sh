#!/usr/bin/env bash
# IDM-009 live run. Usage: run.sh product|mutant OUT_DIR
#   product: the release binary ~/nca123/rel/nca-468cc045 (sha256 d64b67a9...).
#   mutant:  ~/nca123/rel/mut-IDM-009, built with  ~/nca123/bin/mutant mutant-recreate-all.patch ~/nca123/rel/mut-IDM-009 468cc045
# A fresh cluster each time (`live clean`, `prepare`, `enroll`), the cluster is removed at the end. Needs sudo (bpftrace).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t14}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?product|mutant}
OUT=$(realpath -m "${2:?out dir}")
export IDM009_MODE=$MODE
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-IDM-009; else export NCA_BIN=$HOME/nca123/rel/nca-468cc045; fi
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
LIVE=$HOME/nca123/bin/live
WORK=$HOME/nca123/live-$LIVE_PREFIX
rm -rf "$OUT"; mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
"$LIVE" clean >"$OUT/clean.log" 2>&1
"$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
"$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
sha256sum "$NCA_BIN" "$WORK/nca" >"$OUT/binary.sha256"
python3 "$HERE/run.py" "$OUT" >"$OUT/run.stdout" 2>&1
echo "run.py exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyse.py" "$OUT" "$WORK/nca" >"$OUT/analyse.stdout" 2>&1
echo "analyse.py exit $?" >>"$OUT/uptime.txt"
tail -n 40 "$OUT/run.stdout" | cut -c1-300
cut -c1-1200 "$OUT/analyse.stdout" | head -60
