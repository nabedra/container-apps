#!/usr/bin/env bash
# COR-211. Usage: run.sh OUT_DIR [full|shake|control|clean]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN. The script makes its own cluster
# of three machines (fleet.sh with FLEET_SIZE=3 and enroll3.sh); `run.sh OUT_DIR clean` removes it.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor211} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} FLEET_SIZE=3
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-full}
mkdir -p "$OUT"
if [ "$MODE" = clean ]; then
  bash "$FLEET" clean
  exit
fi
{
  echo "mode $MODE; commit $(git -C "$HERE" rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  "$NCA_BIN" --version
  echo "sdk tree $(git -C "$ROOT" rev-parse HEAD:sdk/python/src); python $(python3 --version 2>&1)"
  echo "host: $(nproc) cpus, $(uname -r), docker $(docker version --format '{{.Server.Version}}')"
  echo "before the cluster: $(uptime)"
} >"$OUT/env.txt"
bash "$FLEET" up "$OUT/fleet.log" || exit 3
bash "$HERE/enroll3.sh" >"$OUT/enroll.txt" 2>&1 || { cat "$OUT/enroll.txt"; exit 3; }

REG=$LIVE_SUBNET_PREFIX.29:5000
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
repo=$port/live/cor211
: >"$OUT/images.log"
push() { # tag, then docker build arguments
  local tag=$1
  shift
  docker build -q -t "$repo:$tag" "$@" >>"$OUT/images.log" 2>&1 || exit 3
  docker push "$repo:$tag" >>"$OUT/images.log" 2>&1 || exit 3
  docker image rm "$repo:$tag" >/dev/null 2>&1
}
push v1 --build-arg TAG=v1 "$HERE/image"
push v2 --build-arg TAG=v2 "$HERE/image"
mkdir -p "$LIVE_WORK/empty"
printf 'FROM busybox:stable\nLABEL cor211=exit1\nCMD ["sh", "-c", "exit 1"]\n' >"$LIVE_WORK/Dockerfile.exit1"
push exit1 -f "$LIVE_WORK/Dockerfile.exit1" "$LIVE_WORK/empty"
v2_digest=$(awk '$1 == "v2:" && $2 == "digest:" { print $3 }' "$OUT/images.log")
[ -n "$v2_digest" ] || exit 3
echo "v2 image digest $v2_digest" >>"$OUT/env.txt"

# The part with a bound in time runs first: wait for a 1-minute load below 8, for up to 30 minutes
# (a shake-out judges nothing).
waited=0
while [ "$MODE" != shake ] && awk '{ exit !($1 >= 8) }' /proc/loadavg && [ $waited -lt 1800 ]; do
  sleep 30
  waited=$((waited + 30))
done
echo "waited ${waited}s for load; driver start: $(uptime)" >>"$OUT/env.txt"

rm -f "$OUT/stop"
python3 "$HERE/sampler.py" "$LIVE_PREFIX" "$OUT/docker.jsonl" "$OUT/stop" >"$OUT/sampler.err" 2>&1 &
sampler=$!
sleep 3
PYTHONPATH="$ROOT/sdk/python/src" PYTHONDONTWRITEBYTECODE=1 timeout 2400 python3 -u "$HERE/driver.py" \
  --prefix "$LIVE_PREFIX" --subnet "$LIVE_SUBNET_PREFIX" --key-file "$LIVE_WORK/api_key" \
  --registry "$REG" --mode "$MODE" --out "$OUT/polls.jsonl" >"$OUT/driver.out" 2>"$OUT/driver.err"
rc=$?
echo "driver exit $rc; end: $(uptime)" >>"$OUT/env.txt"
sleep 2
touch "$OUT/stop"
wait $sampler
rm -f "$OUT/stop"
for m in m1 m2 m3; do
  docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
    grep -E 'WARN|ERROR|rollout|leader' | grep -v 'nca_v1' >"$OUT/journal-$m.log"
done
gzip -f "$OUT/polls.jsonl" "$OUT/docker.jsonl" "$OUT"/journal-m?.log
python3 "$HERE/analyze.py" "$OUT/polls.jsonl.gz" "$OUT/docker.jsonl.gz" "$MODE" "$v2_digest" >"$OUT/checks.txt" 2>&1
verdict=$?
echo "analyze exit $verdict" >>"$OUT/env.txt"
cat "$OUT/checks.txt"
tail -5 "$OUT/driver.err"
exit $verdict
