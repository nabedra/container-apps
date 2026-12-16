#!/usr/bin/env bash
# FT-024 live run. Usage: run.sh OUT_DIR [--control] [run.py options]   (the cluster must be up: up.sh)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE. Pushes python:3.11-alpine (already on the host) into the fixture
# registry as live/py024:1, runs run.py, saves the log of the test DNS server, then analyze.py.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft024} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
base="${ref%busybox:stable}py024"
docker tag python:3.11-alpine "$base:1"
docker push "$base:1" >"$OUT/push.log" 2>&1
sha256sum "$WORK/nca" >"$OUT/binary.sha256"
docker image inspect -f '{{.Id}} {{index .RepoTags 0}}' python:3.11-alpine >"$OUT/images.txt"
docker inspect -f '{{.Config.Image}} {{.Image}}' "$LIVE_PREFIX-dns" >>"$OUT/images.txt"
uptime >"$OUT/uptime.txt"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/run.py" "$OUT" "$@" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
docker logs --timestamps "$LIVE_PREFIX-dns" >"$OUT/dns-server.log" 2>&1
uptime >>"$OUT/uptime.txt"
docker image rm "$base:1" >/dev/null 2>&1 || true
