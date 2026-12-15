#!/usr/bin/env bash
# COR-077 live run. Usage: run.sh OUT_DIR [--control]   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE; NCA_BIN names the binary of the cluster.
# Pushes python:3.11-alpine and python:3.11-slim-bookworm (already on the host) into the fixture registry as
# live/py077:1 and :2, runs run.py (deploy, roll, scale, probes), then analyze.py.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor077} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
base="${ref%busybox:stable}py077"
docker tag python:3.11-alpine "$base:1" && docker tag python:3.11-slim-bookworm "$base:2"
docker push "$base:1" >"$OUT/push.log" 2>&1 && docker push "$base:2" >>"$OUT/push.log" 2>&1
sha256sum "$WORK/nca" >"$OUT/binary.sha256"
docker image inspect -f '{{.Id}} {{index .RepoTags 0}}' python:3.11-alpine python:3.11-slim-bookworm >"$OUT/images.txt"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" ${2:-} 2>&1 | tee "$OUT/analyze.log"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
docker image rm "$base:1" "$base:2" >/dev/null 2>&1 || true
