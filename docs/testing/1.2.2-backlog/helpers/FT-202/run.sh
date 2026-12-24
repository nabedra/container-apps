#!/usr/bin/env bash
# FT-202. Usage: run.sh OUT_DIR [product|shake|control-rollback|control-retire]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN. The script makes its own cluster of
# three machines (fleet.sh with FLEET_SIZE=3 and enroll3.sh), and removes it with `run.sh OUT_DIR clean`.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft202} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} FLEET_SIZE=3
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
mkdir -p "$OUT"
if [ "$MODE" = clean ]; then
  bash "$FLEET" clean
  exit
fi
D_READY=570 E_READY=630 ARGS=()
case $MODE in
product) ;;
shake)
  D_READY=15 E_READY=75
  ARGS=(--period 90)
  ;;
control-rollback) ARGS=(--only p-b --period 120 --fix 0) ;;
control-retire) ARGS=(--only l-c --period 120 --fix 0) ;;
*) exit 2 ;;
esac
# A timed run waits for a 1-minute load below 8, for up to 30 minutes (a shake-out judges nothing).
waited=0
while [ "$MODE" != shake ] && awk '{ exit !($1 >= 8) }' /proc/loadavg && [ $waited -lt 1800 ]; do
  sleep 30
  waited=$((waited + 30))
done
{
  echo "mode $MODE; commit $(git -C "$HERE" rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  "$NCA_BIN" --version
  echo "host: $(nproc) cpus, $(uname -r), docker $(docker version --format '{{.Server.Version}}')"
  echo "waited ${waited}s for load; start: $(uptime)"
} >"$OUT/env.txt"
bash "$FLEET" up "$OUT/fleet.log" || exit 3
bash "$HERE/enroll3.sh" >"$OUT/enroll.txt" 2>&1 || { cat "$OUT/enroll.txt"; exit 3; }

REG=$LIVE_SUBNET_PREFIX.29:5000
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
repo=$port/live/ft202
: >"$OUT/images.log"
push() { # tag, then docker build arguments
  local tag=$1
  shift
  docker build -q -t "$repo:$tag" "$@" >>"$OUT/images.log" 2>&1 || exit 3
  docker push "$repo:$tag" >>"$OUT/images.log" 2>&1 || exit 3
  docker image rm "$repo:$tag" >/dev/null 2>&1
}
push v1 --build-arg BODY=v1 "$HERE/image"
push never --build-arg BODY=v2never --build-arg READY_AFTER=100000000 "$HERE/image"
push at-d --build-arg BODY=v2 --build-arg READY_AFTER=$D_READY "$HERE/image"
push at-e --build-arg BODY=v2 --build-arg READY_AFTER=$E_READY "$HERE/image"
push good --build-arg BODY=v2good "$HERE/image"
printf 'FROM busybox:stable\nLABEL ft202=exit1\nCMD ["sh", "-c", "exit 1"]\n' >"$LIVE_WORK/Dockerfile.exit1"
printf 'FROM busybox:stable\nLABEL ft202=flap\nCMD ["sh", "-c", "sleep 3; exit 1"]\n' >"$LIVE_WORK/Dockerfile.flap"
mkdir -p "$LIVE_WORK/empty"
push exit1 -f "$LIVE_WORK/Dockerfile.exit1" "$LIVE_WORK/empty"
push flap -f "$LIVE_WORK/Dockerfile.flap" "$LIVE_WORK/empty"

docker cp "$HERE/driver.py" "$LIVE_PREFIX-client:/driver.py"
rm -f "$OUT/stop"
python3 "$HERE/sampler.py" "$LIVE_PREFIX" "$OUT/sampler.jsonl" "$OUT/stop" >"$OUT/sampler.err" 2>&1 &
sampler=$!
echo "driver start: $(uptime)" >>"$OUT/env.txt"
CX_TIMEOUT=3600 ~/nca123/bin/live client m1 python3 -u /driver.py --registry "$REG" \
  --ingress "$LIVE_SUBNET_PREFIX.11,$LIVE_SUBNET_PREFIX.12" "${ARGS[@]}" >"$OUT/driver.jsonl" 2>"$OUT/driver.err"
rc=$?
echo "driver exit $rc; end: $(uptime)" >>"$OUT/env.txt"
touch "$OUT/stop"
wait $sampler
rm -f "$OUT/stop"
# The daemons' own lines about rollouts and probes, for the note.
for m in m1 m2 m3; do
  docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
    grep -E 'WARN|ERROR|rollout|leader' | grep -v 'nca_v1' >"$OUT/journal-$m.log"
done
gzip -f "$OUT/driver.jsonl" "$OUT/sampler.jsonl"
python3 "$HERE/analyze.py" "$OUT/driver.jsonl.gz" "$OUT/sampler.jsonl.gz" >"$OUT/checks.txt" 2>&1
verdict=$?
echo "analyze exit $verdict" >>"$OUT/env.txt"
cat "$OUT/checks.txt"
tail -5 "$OUT/driver.err"
exit $verdict
