#!/usr/bin/env bash
# PYFT-011, live part: 4 Docker machines (controllers m1, m2, m4, worker m3) on release nca-99c364ed, then live_check.py.
# Usage: bash run_live.sh        (about 10 minutes; leaves nothing behind: `live clean` at the end)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyft011} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/../../evidence/assets/PYFT-011/live
mkdir -p "$OUT"
PY=${PY:-python3}
{ date -u; uptime; "$PY" --version; sha256sum "$NCA_BIN" | cut -c1-16; } >"$OUT/uptime.txt" 2>&1
~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; ~/nca123/bin/live clean >/dev/null 2>&1; exit 2; }
"$PY" "$HERE/live_check.py" --out "$OUT" >"$OUT/run.log" 2>&1
echo "live check exit $?" | tee -a "$OUT/uptime.txt"
tail -8 "$OUT/run.log"
uptime >>"$OUT/uptime.txt"
~/nca123/bin/live clean >"$OUT/clean.log" 2>&1
echo "left with this prefix: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX") networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX") volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX")" | tee -a "$OUT/uptime.txt"
rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
