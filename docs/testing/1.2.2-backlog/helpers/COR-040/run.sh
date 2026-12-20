#!/usr/bin/env bash
# COR-040 on a live cluster that `~/nca123/bin/live prepare && live enroll` made (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE set,
# NCA_BIN the binary the cluster runs). Usage: run.sh OUT_DIR [phases A,B,C] [seeds 1-50] [width 5] [budget minutes 45]
# Writes OUT_DIR (polls.jsonl.gz, rounds.jsonl, meta.json, stats, checks.tsv, summary.txt, uptime.txt); exit 1 when a required check fails.
set -u
OUT=$1; PHASES=${2:-A,B,C}; SEEDS=${3:-1-50}; WIDTH=${4:-5}; BUDGET=${5:-45}
HERE=$(cd "$(dirname "$0")" && pwd)
export PYTHONPATH=${PYTHONPATH:-$HOME/nca123/${LIVE_CLONE:-f4}/sdk/python/src}
mkdir -p "$OUT"
{ echo "start $(date -u +%FT%TZ)"; uptime; echo "binary $NCA_BIN"; sha256sum "$NCA_BIN" | cut -c1-64; } > "$OUT/uptime.txt"
python3 "$HERE/judge.py" > "$OUT/judge-selftest.txt" 2>&1
python3 "$HERE/rounds.py" "$OUT" --phases "$PHASES" --seeds "$SEEDS" --width "$WIDTH" --budget-min "$BUDGET" > "$OUT/run.log" 2>&1
echo "rounds exit $?" >> "$OUT/uptime.txt"
{ echo "end $(date -u +%FT%TZ)"; uptime; } >> "$OUT/uptime.txt"
python3 "$HERE/check.py" "$OUT"
