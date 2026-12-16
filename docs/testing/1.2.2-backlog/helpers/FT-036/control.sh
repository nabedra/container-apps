#!/usr/bin/env bash
# FT-036 negative control: phase 1 only, 60 s, 10 s sampling, against a cluster of five machines running the build of
# status-through-leader.patch (up.sh with FT036_STANDBY=0 and NCA_BIN set to that build).
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=$(realpath -m "${1:?usage: control.sh OUTDIR}")
mkdir -p "$OUT"
{ echo "load average at the start $(cut -d' ' -f1-3 /proc/loadavg)"; uptime; } >"$OUT/host.txt"
FT036_STANDBY=0 python3 "$SELF/check.py" "$OUT" --phases p1 --outage 60 --proofs 25 --timed 35 --trace "" --text 35 --settle 5 >"$OUT/stdout.log" 2>&1
echo "check.py exit $?" >>"$OUT/stdout.log"
{ echo "load average at the end $(cut -d' ' -f1-3 /proc/loadavg)"; uptime; } >>"$OUT/host.txt"
tail -n 30 "$OUT/stdout.log"
