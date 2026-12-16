#!/usr/bin/env bash
# usage: run-live.sh OUTNAME [--shared]
#   persistent run (5 s settle):  COR321_SETTLE_MS=5000  run-live.sh OUTNAME
#   shared run (30 s settle):     COR321_SETTLE_MS=30000 run-live.sh OUTNAME --shared
export LIVE_PREFIX=nca-bl-cor321 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t9
export PYTHONPATH=$HOME/nca123/t9/sdk/python/src
OUT=$HOME/nca123/t9/.run/$1
mkdir -p "$OUT"
cd ~/nca123/t9 || exit 1
uptime >"$OUT/uptime-start.txt"
git rev-parse HEAD >"$OUT/commit.txt"
python3 docs/testing/1.2.2-backlog/helpers/COR-321/live_collect.py "$OUT" ${2:+"$2"} >"$OUT/collect.log" 2>&1
echo "collect exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
tail -5 "$OUT/collect.log"
python3 docs/testing/1.2.2-backlog/helpers/COR-321/analyze.py "$OUT" >"$OUT/analyze.log" 2>&1
echo "analyze exit $?" >>"$OUT/exit.txt"
cut -c1-1500 "$OUT/analyze.log"
cat "$OUT/uptime-start.txt" "$OUT/uptime-end.txt"
