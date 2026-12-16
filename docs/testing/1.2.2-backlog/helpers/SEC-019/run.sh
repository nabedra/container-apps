#!/usr/bin/env bash
# SEC-019 live run. Usage: run.sh OUT_DIR product|control [--retry]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare; ~/nca123/bin/live enroll
# Builds the two static C tools (gcc), commits busybox plus sec019net into the image <registry>/live/sec019:1 and pushes
# it to the cluster's fixture registry, runs run.py (120 s of traffic, 50 changes, 12 daemon events; --retry adds the
# 40 s stage with a failing nft) and then analyze.py (exit 1 when a check fails; for `control` exit 0 when the control
# did what it must). The local image tags are removed at the end.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec019} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
shift 2 || true
mkdir -p "$OUT/bin"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
gcc -O2 -Wall -Wextra -static -o "$OUT/bin/sec019net" "$HERE/sec019net.c" || exit 2
gcc -O2 -Wall -Wextra -static -o "$OUT/bin/nftgen" "$HERE/nftgen.c" || exit 2
sha256sum "$OUT/bin/sec019net" "$OUT/bin/nftgen" >"$OUT/bin.sha256"
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/sec019:1
cid=$(docker create busybox:stable true)
docker cp "$OUT/bin/sec019net" "$cid:/bin/sec019net"
docker commit "$cid" "$LIVE_PREFIX-img:1" >/dev/null
docker rm "$cid" >/dev/null
docker tag "$LIVE_PREFIX-img:1" "$ref"
docker push "$ref" >"$OUT/push.log" 2>&1 || { echo "push failed"; tail -3 "$OUT/push.log"; exit 2; }
uptime >"$OUT/uptime.txt"
python3 "$HERE/run.py" "$OUT" "$MODE" "$@" >"$OUT/stdout.log" 2>&1
echo "run exit $?" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
if [ "$MODE" = control ]; then
    python3 "$HERE/analyze.py" "$OUT" --control | tee "$OUT/analysis.txt"
else
    python3 "$HERE/analyze.py" "$OUT" | tee "$OUT/analysis.txt"
fi
rc=${PIPESTATUS[0]}
docker image rm "$ref" "$LIVE_PREFIX-img:1" >/dev/null 2>&1 || true
exit "$rc"
