#!/usr/bin/env bash
# RES-014 live run on a fresh cluster of three machines. Usage: run.sh OUT_DIR
#   needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, NCA_BIN (and the host's busybox:stable and the fixture images).
# Stages (about 45 minutes): cluster; 34 images pushed to the fixture registry only; config read and daemons restarted;
# observers (engine events and a once-a-second container list on every machine); two images pulled by hand on every machine;
# driver (30 job runs, 30 rollouts); 7 minutes after the last rollout settled the images of every machine are listed;
# the logs are read, the stopped app is started; evaluate.py judges.
# KEEP=1 leaves the cluster up. The images built on the host are removed at the end.
set -uo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SIG=$LIVE_WORK/signals
LIVE=$HOME/nca123/bin/live
REG=$LIVE_SUBNET_PREFIX.29:5000
mkdir -p "$OUT"
cd "$SELF/../../../../.."
say() { echo "$(date +%T) $*" | tee -a "$OUT/run.log"; }
mark() { echo "$(date +%s.%N) $*" >>"$OUT/marks.txt"; }

say "df C: $(df -h /mnt/c | tail -1)"
uptime >"$OUT/uptime-start.txt"
$LIVE clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
mkdir -p "$SIG"; rm -f "$SIG"/*
bash "$SELF/images.sh" >"$OUT/images.log" 2>&1 || { tail -5 "$OUT/images.log"; exit 2; }
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'; } >"$OUT/env.txt" 2>&1
say "cluster and images ready"

# the daemon's configuration: every key of the installed file, and a restart of the three daemons
for m in m1 m2 m3; do
  c=$LIVE_PREFIX-$m
  docker exec "$c" cat /etc/nca/config.json >"$OUT/config-$m.json"
  say "config $m: $(grep -c . "$OUT/config-$m.json") lines; keys naming image, retention, collect, prune, keep or ttl: $(grep -i -c -E 'image|retention|collect|prune|keep|ttl' "$OUT/config-$m.json")"
done
grep -h -i -E 'image|retention|collect|prune|keep|ttl' "$OUT"/config-m1.json | sed 's/^/  m1 /' | tee -a "$OUT/run.log"
for m in m1 m2 m3; do docker exec "$LIVE_PREFIX-$m" nca restart >/dev/null 2>&1; done
for m in m1 m2 m3; do
  for _ in $(seq 60); do docker exec "$LIVE_PREFIX-$m" test -S /run/nca/nca.sock && break; sleep 1; done
done
sleep 10
$LIVE cli m1 machines | python3 -c 'import json,sys; print("machines after restart:", [(m["id"][-1], m["state"]) for m in json.load(sys.stdin)["items"]])' | tee -a "$OUT/run.log"

# observers and the first snapshots
rm -f "$OUT/stop"
python3 "$SELF/observe.py" "$OUT" >"$OUT/observe.log" 2>&1 &
OBS=$!
sleep 5
bash "$SELF/snap.sh" "$OUT" S0
: >"$OUT/manual-pulls.txt"
for m in m1 m2 m3; do
  for ref in "$REG/live/operator:1" "$REG/live/rollapp:01"; do
    docker exec "$LIVE_PREFIX-$m" docker pull "$ref" >/dev/null 2>&1 && echo "$(date +%s) $m $ref" >>"$OUT/manual-pulls.txt"
  done
done
cat "$OUT/manual-pulls.txt" | tee -a "$OUT/run.log" | wc -l
bash "$SELF/snap.sh" "$OUT" S1
say "S1 taken; starting the driver"

CX_TIMEOUT=7200 $LIVE client m2 python3 - "$REG" <"$SELF/driver.py" >"$OUT/driver.log" 2>"$OUT/driver.err" &
DRV=$!
w() { local n=$1 f=$2; for _ in $(seq "$n"); do [ -e "$f" ] && return 0; sleep 2; done; return 1; }
w 150 "$SIG/ready-for-loop" || { say "driver setup did not finish"; tail -3 "$OUT/driver.err"; }
bash "$SELF/snap.sh" "$OUT" S2
uptime >"$OUT/uptime-loop-start.txt"
touch "$SIG/go-loop"
say "S2 taken; loop started"
w 1500 "$SIG/last_update" || say "the loop did not finish in 50 minutes"
LU=$(cat "$SIG/last_update" 2>/dev/null || echo 0)
bash "$SELF/snap.sh" "$OUT" S3
uptime >"$OUT/uptime-last-update.txt"
say "last update at $LU; S3 taken; waiting 420 s"
while ! python3 -c "import sys, time; sys.exit(0 if time.time() >= $LU + 420 else 1)"; do sleep 2; done
bash "$SELF/snap.sh" "$OUT" S4
uptime >"$OUT/uptime-plus7.txt"
say "S4 taken at +7 minutes"
touch "$SIG/go2"
w 150 "$SIG/driver_done" || say "driver did not finish"
bash "$SELF/snap.sh" "$OUT" S5

# self-test of the comparison (not the product): remove the unused images of m3 by hand, then list again
c=$LIVE_PREFIX-m3
docker exec "$c" sh -c '
used=$(docker ps -aq --no-trunc | xargs -r docker inspect --format "{{.Image}}" | sort -u)
for i in $(docker images -aq --no-trunc); do
  ref=$(docker image inspect "$i" --format "{{index .RepoTags 0}} {{index .RepoDigests 0}}" 2>/dev/null)
  case "$ref" in *"/live/rollapp"*|*"/live/job"*|*"/live/stopapp"*|*"/live/steady"*) ;; *) continue ;; esac
  echo "$used" | grep -q "$i" || docker image rm "$i" >/dev/null 2>&1
done' >/dev/null 2>&1
bash "$SELF/snap.sh" "$OUT" S6
touch "$OUT/stop"
sleep 3
kill "$OBS" 2>/dev/null
docker exec "$LIVE_PREFIX-registry" true && docker logs "$LIVE_PREFIX-registry" 2>&1 | gzip >"$OUT/registry.log.gz"
cp "$SIG/pods.jsonl" "$OUT/pods.jsonl" 2>/dev/null
wait "$DRV" 2>/dev/null
python3 "$SELF/evaluate.py" "$OUT" 2>&1 | tee "$OUT/evaluate.out"
rc=${PIPESTATUS[0]}
uptime >"$OUT/uptime-end.txt"
bash "$SELF/images.sh" clean
if [ -z "${KEEP:-}" ]; then bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1; $LIVE clean >/dev/null 2>&1; fi
exit "$rc"
