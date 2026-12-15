#!/usr/bin/env bash
# COR-056 live run. Usage: run.sh LABEL   (LABEL real|mutant; NCA_BIN=... selects the daemon binary; needs LIVE_PREFIX,
# LIVE_SUBNET_PREFIX, LIVE_CLONE; CASES=1 runs only case 1 (the negative control); SKIP_CLUSTER=1 reuses a running cluster)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor056} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t13}
LABEL=${1:-real}
[ "$LABEL" = mutant ] && export CASES=${CASES:-1}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$HERE/../../evidence/assets/COR-056/$LABEL
mkdir -p "$OUT"
LIVE=$HOME/nca123/bin/live
IMAGE_DIR=$HERE/../COR-055/image
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
  # the image of COR-055, built from the local python:3.14-slim-trixie and pushed to the fixture registry
  port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
  ref=$port/live/cor056health:1
  docker build -q -t "$ref" "$IMAGE_DIR" >"$OUT/build.log" 2>&1 || { cat "$OUT/build.log"; exit 1; }
  docker push "$ref" >>"$OUT/build.log" 2>&1 || { tail "$OUT/build.log"; exit 1; }
  for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" docker pull -q "$LIVE_SUBNET_PREFIX.29:5000/live/cor056health:1" >>"$OUT/build.log" 2>&1
  done
fi
"$LIVE" cli m1 version >"$OUT/version.txt" 2>&1
sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" >"$OUT/binary.sha256"
git -C "$HERE" rev-parse HEAD >"$OUT/commit.txt"
python3 "$HERE/check.py" "$LIVE_SUBNET_PREFIX.29:5000/live/cor056health:1" "$OUT" "$LABEL" 2>&1 | tee "$OUT/check.log" | cut -c1-1500
echo "exit ${PIPESTATUS[0]}"
