#!/usr/bin/env bash
# FT-036 on the cluster of up.sh. Usage:
#   export LIVE_PREFIX=nca-bl-ft036 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t2 NCA_BIN=~/nca123/rel/nca-d93679da
#   bash up.sh UP_LOG; (strace is installed in each machine: apt-get update; apt-get install -y strace)
#   bash run.sh OUTDIR        the full check: phase 1 and phase 2, 300 s each, 10 s sampling (about 25 minutes)
# Negative control: build status-through-leader.patch with ~/nca123/bin/mutant, then
#   FT036_STANDBY=0 NCA_BIN=~/nca123/rel/mut-FT-036 bash up.sh UP_LOG; bash control.sh OUTDIR
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=$(realpath -m "${1:?usage: run.sh OUTDIR}")
mkdir -p "$OUT"
{ echo "load average at the start $(cut -d' ' -f1-3 /proc/loadavg)"; uptime; } >"$OUT/host.txt"
python3 "$SELF/check.py" "$OUT" >"$OUT/stdout.log" 2>&1
echo "check.py exit $?" >>"$OUT/stdout.log"
{ echo "load average at the end $(cut -d' ' -f1-3 /proc/loadavg)"; uptime; } >>"$OUT/host.txt"
tail -n 30 "$OUT/stdout.log"
