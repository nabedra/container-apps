#!/usr/bin/env bash
# COR-073 live run. Usage: run.sh OUT_DIR    (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Pushes python:3.11-slim-bookworm (from the local image store) to the cluster's fixture registry as
# live/py:3.11, deploys 3 apps in a ring of connects_to, measures, and removes the pushed tag.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor073} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t12}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
