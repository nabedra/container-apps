#!/usr/bin/env bash
# FT-203. Usage: run.sh OUT_DIR [product|shake|control]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE (NCA_BIN for the control), then
# `~/nca123/bin/live prepare && ~/nca123/bin/live enroll`. Builds the pod image, pushes it to the
# fixture's registry, runs driver.py and judges its record with analyze.py. Exit 0 when every check
# holds. The timed part of a product run holds ~/nca123/locks/timed.lock (taken by the driver).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft203} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237}
export LIVE_CLONE=${LIVE_CLONE:-t6} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
mkdir -p "$OUT"
BIN=$LIVE_WORK/nca
{
  echo "mode $MODE; commit $(git -C "$HERE" rev-parse HEAD); daemon sha256 $(sha256sum "$BIN" | cut -d' ' -f1)"
  "$BIN" --version
  echo "host: $(nproc) cpus, $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
  echo "start: $(uptime)"
} >"$OUT/env.txt"

repo=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)/live/ft203
docker build -q -t "$repo:1" "$HERE/image" >"$OUT/images.log" 2>&1 || exit 3
docker push "$repo:1" >>"$OUT/images.log" 2>&1 || exit 3
docker image rm "$repo:1" >/dev/null 2>&1

PYTHONPATH=$ROOT/sdk/python/src PYTHONDONTWRITEBYTECODE=1 \
  python3 "$HERE/driver.py" "$OUT" "$MODE" "$LIVE_SUBNET_PREFIX.29:5000/live/ft203:1" 2>&1 | tee "$OUT/driver.log"
rc=${PIPESTATUS[0]}
echo "driver exit $rc; end: $(uptime)" >>"$OUT/env.txt"
[ "$rc" = 0 ] || { echo "driver exit $rc" >>"$OUT/env.txt"; exit 3; }
gzip -f "$OUT/data.jsonl"
python3 "$HERE/analyze.py" "$OUT/data.jsonl.gz" >"$OUT/checks.txt" 2>&1
judged=$?
echo "analyze exit $judged" >>"$OUT/env.txt"
cat "$OUT/checks.txt"
exit $judged
