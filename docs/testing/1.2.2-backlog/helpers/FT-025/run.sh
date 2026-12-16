#!/usr/bin/env bash
# FT-025 live run. Usage: run.sh OUT_DIR [run.py options]      (the cluster must be up: up.sh)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE. It
#  - records the sha256 of analyze.py (its expectations are fixed before the run) and of every helper,
#  - pushes python:3.11-alpine (already on the host) into the fixture registry as live/py025:1,
#  - starts three light background processes on the host: the target map server (on the network's gateway address), the
#    monitor (stall probe and load average) and the log streamer for the probe pods,
#  - runs run.py, stops the background processes and runs analyze.py.
# The mode of run.py is in the options (--mode control for the negative control, with analyze.py --control).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft025} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t17}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT/streams"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
ref=$(cat "$WORK/registry-push-ref")                 # 127.0.0.1:<port>/live/busybox:stable
base="${ref%busybox:stable}py025"
(cd "$HERE" && sha256sum analyze.py run.py probe.py server.py targets.py mon.py stream.py run.sh up.sh) >"$OUT/helpers.sha256"
git -C "$HERE" rev-parse HEAD >"$OUT/commit.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256"
docker tag python:3.11-alpine "$base:1"
docker push "$base:1" >"$OUT/push.log" 2>&1
docker image inspect -f '{{.Id}} {{index .RepoTags 0}}' python:3.11-alpine >"$OUT/images.txt"
uptime >"$OUT/uptime.txt"
python3 "$HERE/targets.py" "$LIVE_SUBNET_PREFIX.1" 8099 "$OUT/targets-current.json" >"$OUT/targets-server.log" 2>&1 &
TP=$!
python3 "$HERE/mon.py" "$OUT/mon" >"$OUT/mon.out" 2>&1 &
MP=$!
python3 "$HERE/stream.py" "$OUT/streams" >"$OUT/stream.out" 2>&1 &
SP=$!
echo "$TP $MP $SP" >"$OUT/bg.pids"
sleep 1
python3 "$HERE/run.py" "$OUT" "$@" 2>&1 | tee "$OUT/run.log"
echo "run exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
sleep 3
kill -TERM "$SP" 2>/dev/null; sleep 4
kill "$TP" "$MP" 2>/dev/null
uptime >>"$OUT/uptime.txt"
docker image rm "$base:1" >/dev/null 2>&1 || true
MODEARG=""
case " $* " in *" --mode control "*) MODEARG="--control" ;; *" --mode phase3 "*) MODEARG="--phase3-only" ;; esac
python3 "$HERE/analyze.py" "$OUT" $MODEARG 2>&1 | tee "$OUT/analysis.txt" | tail -n 120
