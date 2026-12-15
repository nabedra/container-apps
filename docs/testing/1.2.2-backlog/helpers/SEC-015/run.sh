#!/usr/bin/env bash
# SEC-015 live run. Usage: run.sh OUT_DIR RUNID   (cluster must be up: live prepare && live enroll)
# RUNID is part of every marker: p for the product, c for the control with the candidate drop rule.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE; NCA_BIN names the binary of the cluster.
# Pushes python:3.11-alpine (already on the host) into the fixture registry as live/py015:1, runs run.py (deploy,
# captures, probes, echo), then analyze.py. Needs sudo for nsenter and tcpdump (the WSL user has it without a password).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec015} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t10}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
RUNID=${2:-p}
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
base="${ref%busybox:stable}py015"
docker tag python:3.11-alpine "$base:1"
docker push "$base:1" >"$OUT/push.log" 2>&1
sha256sum "$WORK/nca" >"$OUT/binary.sha256"
docker image inspect -f '{{.Id}} {{index .RepoTags 0}}' python:3.11-alpine python:3.11-slim-bookworm >"$OUT/images.txt"
{ echo "tcpdump: $(tcpdump --version 2>&1 | head -1)"; echo "kernel: $(uname -r)"; } >"$OUT/tools.txt"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/run.py" "$OUT" "$RUNID" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/analyze.stdout"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
docker image rm "$base:1" >/dev/null 2>&1 || true
