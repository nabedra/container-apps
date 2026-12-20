#!/usr/bin/env bash
# usage: cor321-short.sh OUTNAME   (on a cluster that is up with the scaled settle)
export LIVE_PREFIX=nca-bl-cor321 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t9
export PYTHONPATH=$HOME/nca123/t9/sdk/python/src
OUT=$HOME/nca123/t9/.run/$1
mkdir -p "$OUT"
cd ~/nca123/t9 || exit 1
uptime >"$OUT/uptime-start.txt"
python3 docs/testing/1.2.2-backlog/helpers/COR-321/live_collect.py "$OUT" --short-only >"$OUT/collect.log" 2>&1
echo "collect exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
tail -4 "$OUT/collect.log"
python3 docs/testing/1.2.2-backlog/helpers/COR-321/analyze.py "$OUT" >"$OUT/analyze.log" 2>&1
grep "E1\[short\|E8\|INFO" "$OUT/analyze.log" | cut -c1-1600
cat "$OUT/uptime-start.txt" "$OUT/uptime-end.txt"
