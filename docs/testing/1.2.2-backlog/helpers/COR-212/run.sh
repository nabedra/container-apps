#!/usr/bin/env bash
# COR-212. Usage: run.sh OUT_DIR [product|shake|control-noquery|control-restart|control-4xx|rerun7|shake7]
# rerun7: point (7) alone, under the lock, after waiting up to 60 minutes for a load below 8. shake7: its smallest
# run (the 200 case), not counted. Both keep /var/lib/nca of the four machines in memory.
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE (and NCA_BIN for a control). The script makes the cluster with
# `live prepare && live enroll`, builds the test image, takes the shared timing lock for the product run, runs the
# driver and judges it. It leaves the cluster up: remove it with `~/nca123/bin/live clean`.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor212} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
MODE=${2:-product}
LIVE=$HOME/nca123/bin/live
mkdir -p "$OUT"
MAXWAIT=1800 TMPFS=0
case $MODE in
rerun7) PARTS=7 HOLD=0 LOCK=1 MAXWAIT=3600 TMPFS=1; unset COR212_CASES ;;
shake7) PARTS=7 HOLD=0 LOCK=0 TMPFS=1; export COR212_CASES=200 ;;
product) PARTS=2,3,4,5,6,7 HOLD=305 LOCK=1 ;;
shake) PARTS=2,3,4,5,6,7 HOLD=30 LOCK=0; export COR212_CASES=${COR212_CASES:-302,404,late,refused,tcp-open,tcp-closed} ;;
control-noquery) PARTS=2 HOLD=60 LOCK=0 ;;
control-restart) PARTS=6 HOLD=0 LOCK=0 ;;
control-4xx) PARTS=7 HOLD=0 LOCK=0 ;;
*) exit 2 ;;
esac

{
  echo "mode $MODE; commit $(git -C "$HERE" rev-parse HEAD); binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  "$NCA_BIN" --version
  echo "host: $(nproc) cpus, $(uname -r), docker $(docker version --format '{{.Server.Version}}')"
} >"$OUT/env.txt"
"$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 3; }
if [ "$TMPFS" = 1 ]; then
  for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /var/lib/nca; mount -t tmpfs -o size=1g,mode=700 tmpfs /var/lib/nca' || exit 3
  done
fi
"$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 3; }
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/cor212:1
docker build -q -t "$ref" "$HERE/image" >"$OUT/images.log" 2>&1 || { cat "$OUT/images.log"; exit 3; }
docker push "$ref" >>"$OUT/images.log" 2>&1 || { tail -3 "$OUT/images.log"; exit 3; }
docker image rm "$ref" >/dev/null 2>&1
for m in m1 m2 m3 m4; do
  docker exec "$LIVE_PREFIX-$m" docker pull -q "$LIVE_SUBNET_PREFIX.29:5000/live/cor212:1" >>"$OUT/images.log" 2>&1 || exit 3
done

if [ "$TMPFS" = 1 ]; then
  for m in m1 m2 m3 m4; do
    echo "$m /var/lib/nca: $(docker exec "$LIVE_PREFIX-$m" findmnt -no FSTYPE,OPTIONS /var/lib/nca | tr '\n' ' ')" >>"$OUT/env.txt"
  done
fi

# A counted run waits for a 1-minute load below 8 (a control: below 12), for up to 30 minutes.
cat >"$OUT/drive.sh" <<'EOF'
limit=$1; shift
[ -z "${asked:-}" ] || echo "lock held after $(($(date +%s) - asked)) s" >>"$OUT/env.txt"
waited=0
while [ "$limit" != 0 ] && awk -v l="$limit" '{ exit !($1 >= l) }' /proc/loadavg && [ $waited -lt ${MAXWAIT:-1800} ]; do
  sleep 30
  waited=$((waited + 30))
done
echo "waited ${waited}s for a load below $limit; start $(date -u +%FT%TZ): $(uptime)" >>"$OUT/env.txt"
PYTHONPATH="$ROOT/sdk/python/src" python3 -u "$HERE/check.py" "$OUT" "$@" >"$OUT/driver.log" 2>&1
rc=$?
echo "driver exit $rc; end $(date -u +%FT%TZ): $(uptime)" >>"$OUT/env.txt"
exit $rc
EOF
export OUT HERE ROOT MAXWAIT
IMAGE=$LIVE_SUBNET_PREFIX.29:5000/live/cor212:1
if [ "$LOCK" = 1 ]; then
  asked=$(date +%s)
  export asked
  echo "lock asked $(date -u +%FT%TZ): $(uptime)" >>"$OUT/env.txt"
  flock "$HOME/nca123/locks/timed.lock" bash "$OUT/drive.sh" 8 "$IMAGE" "$PARTS" "$HOLD"
else
  limit=0
  case $MODE in shake*) ;; *) limit=12 ;; esac
  bash "$OUT/drive.sh" $limit "$IMAGE" "$PARTS" "$HOLD"
fi
drc=$?
rm -f "$OUT/drive.sh"
if [ "$TMPFS" = 1 ]; then
  for m in m1 m2 m4; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso-precise |
      grep -E 'openraft.*(election|becomes leader|becomes follower|steps down|heartbeat)' | cut -c1-300 | sed "s/^/$m /"
  done >"$OUT/elections.log"
fi
find "$OUT" -name '*.jsonl' -exec gzip -f {} +
find "$OUT/logs" -name '*.log' -exec gzip -f {} + 2>/dev/null
python3 "$HERE/analyze.py" "$OUT" "$PARTS" >"$OUT/checks.txt" 2>&1
arc=$?
echo "driver $drc, analyze $arc" >>"$OUT/env.txt"
cat "$OUT/checks.txt"
tail -5 "$OUT/driver.log"
[ $drc = 0 ] && [ $arc = 0 ]
