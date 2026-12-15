#!/usr/bin/env bash
# PYEDGE-007 live part. Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE. SKIP_CLUSTER=1 reuses a running cluster,
# SKIP_PROBE=1 reuses assets/PYEDGE-007/live-answers.json.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-007
LIVE=$HOME/nca123/bin/live
mkdir -p "$OUT"
cd "$REPO"
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" prepare >"$OUT/live-prepare.log" 2>&1 || { tail -n 5 "$OUT/live-prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/live-enroll.log" 2>&1 || { tail -n 5 "$OUT/live-enroll.log"; exit 1; }
fi
IMAGE=$(bash "$HERE/image.sh") || exit 1
echo "image $IMAGE"
{ echo "commit $(git rev-parse HEAD)"; uptime; "$LIVE" cli m1 --version 2>&1 | head -n 1; } >"$OUT/live-env.txt"
if [ "${SKIP_PROBE:-}" != 1 ]; then
  python3 "$HERE/probe.py" "$IMAGE" "$OUT/live-answers.json" >"$OUT/live-probe.log" 2>&1
fi
cat "$HERE/corpus.py" "$HERE/live_check.py" | "$LIVE" client m2 python3 - "$IMAGE" deploy >"$OUT/live-deploy.log" 2>&1
echo "deploy exit $?"
python3 "$HERE/procread.py" >"$OUT/live-procread.log" 2>&1
echo "procread exit $?"
cat "$HERE/corpus.py" "$HERE/live_check.py" | "$LIVE" client m2 python3 - "$IMAGE" refuse >"$OUT/live-refuse.log" 2>&1
echo "refuse exit $?"
uptime >>"$OUT/live-env.txt"
grep -h '^CHECK\|^RESULT' "$OUT/live-deploy.log" "$OUT/live-procread.log" "$OUT/live-refuse.log" | cut -c1-400
