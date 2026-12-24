#!/usr/bin/env bash
# COR-104 on a live cluster that `live prepare && live enroll` already brought up (4 Docker machines, 3 controllers).
# Usage: bash run.sh OUT_DIR              the check against the binary the cluster runs (SEEDS="1,2" for a shake-out)
# The negative control is the same check on a cluster of the mutant (NCA_BIN=~/nca123/rel/mut-COR-104 at `live enroll`).
# Writes only below OUT_DIR; exits 1 when an expectation fails; prints no key.
set -uo pipefail
OUT=${1:?usage: run.sh OUT_DIR}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t13} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.119} LIVE_CLONE=${LIVE_CLONE:-t13}
mkdir -p "$OUT"
{ date -u; uptime; python3 --version; echo "nproc $(nproc)"; docker --version; uname -r; df -h /mnt/c 2>/dev/null | tail -1; } >"$OUT/uptime.txt" 2>&1
# Without the overlay no request reaches a pod on another machine: a fault of the host, not of the product.
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager 2>/dev/null | grep -q 'wg could not configure'; then
  echo "runner without WireGuard" >"$OUT/overlay.txt"
  cat "$OUT/overlay.txt"
  exit 97
fi
cat "$HOME/nca123/live-$LIVE_PREFIX/candidate.sha256" >>"$OUT/uptime.txt" 2>&1
grep MemTotal /proc/meminfo >>"$OUT/uptime.txt"
if [ -n "${SEEDS:-}" ]; then ARGS=(--seed-list "$SEEDS" --wave 2); else ARGS=(--seeds 20 --wave 10); fi
python3 "$HERE/check.py" "${ARGS[@]}" --out "$OUT" >"$OUT/run.log" 2>&1
rc=$?
echo "check exit $rc" | tee -a "$OUT/uptime.txt"
tail -n 40 "$OUT/run.log" | cut -c1-400
uptime >>"$OUT/uptime.txt"
exit $rc
