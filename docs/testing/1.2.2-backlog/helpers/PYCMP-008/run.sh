#!/usr/bin/env bash
# PYCMP-008: build both artifacts, install each into fresh venvs on 3.11-3.14, compare, smoke against the live cluster,
# build the sdist offline, run the py.typed control. Needs a live cluster (live prepare && live enroll) and
# python3.11, 3.12, 3.13 in ~/.local/bin, python3 = 3.14, unshare, network for pip (PyPI).
# Usage: LIVE_PREFIX=nca-bl-pycmp008 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t10 bash run.sh
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycmp008} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t10}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/../../evidence/assets/PYCMP-008
mkdir -p "$OUT"
{ date -u; uptime; python3 --version; ~/.local/bin/python3.11 --version; ~/.local/bin/python3.12 --version; ~/.local/bin/python3.13 --version; } >"$OUT/uptime.txt" 2>&1
python3 -B "$HERE/check.py" --out "$OUT" 2>&1 | tee "$OUT/console.log" | tail -n 200
code=${PIPESTATUS[0]}
uptime >>"$OUT/uptime.txt"
echo "exit code $code" | tee -a "$OUT/uptime.txt"
( cd "$HERE/../../../../.." && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ) | tee -a "$OUT/uptime.txt"
exit $code
