#!/usr/bin/env bash
# COR-065 live run. Usage: run.sh OUT_DIR    (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Builds a second busybox image into the fixture registry (the roll's new image), collects, analyzes.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor065} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
# a new image: busybox plus one label, so its digest differs from the stable tag's (a second tag of the same
# image would resolve to the same digest and roll nothing)
printf 'FROM busybox:stable\nLABEL cor065=v2\n' | docker build -q -t "${ref%:stable}:v2" - >/dev/null
docker push "${ref%:stable}:v2" >/dev/null
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/collect.py" "$OUT" 2>&1 | tee "$OUT/collect.log"
echo "collect exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/analyze.log"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
docker image rm "${ref%:stable}:v2" >/dev/null 2>&1 || true
