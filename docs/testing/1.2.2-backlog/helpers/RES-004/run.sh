#!/usr/bin/env bash
# RES-004 live run. Usage: run.sh OUT_DIR product|control      (control: NCA_BIN=~/nca123/rel/mut-RES-004)
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE in the environment (defaults below). Sets up the cluster unless SKIP_SETUP=1:
#   live prepare (4 machines), the snapshot of m3 before `nca install` (snap/m3-0-before-install.txt), enroll.sh (m1 init, m2 controller
#   --ingress, m3 worker --ingress), then pushes python:3.11-slim-bookworm to the fixture registry as live/py:3.11 and runs run.py.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t8}
MODE=${2:-product}
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-RES-004; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-e7c08286}; fi
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT/snap"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
live=$HOME/nca123/bin/live
if [ "${SKIP_SETUP:-0}" != 1 ]; then
  "$live" clean >/dev/null 2>&1 || true
  "$live" prepare >"$OUT/prepare.log" 2>&1 || { echo "prepare failed"; exit 2; }
  uptime >"$OUT/uptime-start.txt"
  sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
  docker exec -i "$LIVE_PREFIX-m3" sh -s <"$HERE/snap.sh" >"$OUT/snap/m3-0-before-install.txt"
  bash "$HERE/enroll.sh" >"$OUT/enroll.log" 2>&1 || { echo "enroll failed"; exit 2; }
fi
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
sha256sum "$WORK/nca" >"$OUT/installed-binary.sha256"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/py:3.11
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1
python3 "$HERE/run.py" "$OUT" "$MODE" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime-start.txt"
uptime >>"$OUT/uptime-start.txt"
docker image rm "$ref" >/dev/null 2>&1 || true
tail -n 80 "$OUT/run.log"
