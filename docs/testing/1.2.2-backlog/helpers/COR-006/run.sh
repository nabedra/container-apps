#!/usr/bin/env bash
# COR-006 live run. Usage: run.sh OUT_DIR
#
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN; ~/nca123/bin/live prepare   (four machine containers,
# the client, the registry; no daemon yet). This script then
#   1. starts the metadata sink (404) and the webhook receiver (200) and makes one request of its own to each,
#      puts the firewall into the four machine containers, starts the capture of the drop log;
#   2. installs the daemon on m1, m2, m3 (each start timed), runs the positive tests of the drop log, init and the
#      two joins (timed): live check step 1;
#   3. runs steps 2, 3, 5 and 8 from the client container (steps.py);
#   4. installs the daemon on m4 and joins it as a controller (timed), `nca restart` on m2 (timed), a recheck;
#   5. keeps the cluster up until MIN_WINDOW seconds (default 660) after the first daemon start and at least 120 s
#      after the last start or join, then a last recheck, and writes counters and logs.
# Exit status 1 when a step or a timing bound fails. analyse.py then reads the sink log, the drop log and timeline.tsv.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.254} LIVE_CLONE=${LIVE_CLONE:-t16}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-62699a1a}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}"); mkdir -p "$OUT"
SUB=$LIVE_SUBNET_PREFIX
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
FIX=$WORK/fixtures
MIN_WINDOW=${MIN_WINDOW:-660}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
ip_of() { printf '%s.1%s' "$SUB" "${1#m}"; }
now() { date -u +%FT%T.%3NZ; }
ev() { printf '%s\t%s\t%s\n' "$(now)" "$1" "$2" >>"$OUT/timeline.tsv"; }
log() { echo "$(now) $*" | tee -a "$OUT/run.log"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
nca_on() { local m=$1; shift; timeout 120 docker exec -i "$(ctr "$m")" nca --json "$@"; }
RC=0
fail() { RC=1; log "FAIL $*"; }
secs() { python3 -c 'import sys; print("%.3f" % (float(sys.argv[2]) - float(sys.argv[1])))' "$1" "$2"; }
bound() { python3 -c 'import sys; sys.exit(0 if float(sys.argv[1]) <= 30 else 1)' "$1"; }

: >"$OUT/timeline.tsv"
uptime >"$OUT/uptime.txt"; echo "start: $(uptime)" >"$OUT/uptime.txt"
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
log "binary $(cut -c1-16 "$OUT/binary.sha256") load: $(cut -d' ' -f1-3 /proc/loadavg)"

# ---- the fixtures, the firewall, the capture
bash "$HERE/fw.sh" fixtures "$OUT" 2>&1 | tee "$OUT/fixtures.txt"
bash "$HERE/fw.sh" install || { log "firewall install failed"; exit 3; }
bash "$HERE/fw.sh" capture start "$OUT" | tee "$OUT/capture-start.txt"
# a second image with another digest, for the rolling update of step 5
port=$(docker port "$(ctr registry)" 5000/tcp)
printf 'FROM busybox:stable\nLABEL cor006=2\n' | docker build -q -t "$port/live/busybox:v2" - >/dev/null && docker push -q "$port/live/busybox:v2" >/dev/null
docker image rm "$port/live/busybox:v2" >/dev/null 2>&1
umask 077; mkdir -p "$WORK/signals"; head -c 24 /dev/urandom | base64 | tr -d '/+=\n' >"$WORK/signals/hook_secret"
ev - run-begin
T_FIRST=$(date +%s.%N)

# ---- start the daemon on m1, m2, m3; each start timed from `nca install` until `nca status` answers
start_daemon() { # machine
  local m=$1 c s e
  c=$(ctr "$m")
  docker cp "$NCA_BIN" "$c:/usr/local/bin/nca" || return 1
  ev "$m" install-begin; s=$(date +%s.%N)
  docker exec "$c" nca install >>"$OUT/run.log" 2>&1
  for _ in $(seq 120); do docker exec "$c" nca status >/dev/null 2>&1 && break; sleep 0.25; done
  e=$(date +%s.%N); ev "$m" install-ready
  local d; d=$(secs "$s" "$e"); echo "$m start $d" >>"$OUT/timings.txt"
  log "start $m: $d s (load $(cut -d' ' -f1 /proc/loadavg))"
  bound "$d" || fail "start of $m took $d s (> 30)"
}
for m in m1 m2 m3; do start_daemon $m; done
sleep 5
ev - firewall-tests-begin
bash "$HERE/fw.sh" test "$OUT"
ev - firewall-tests-end
bash "$HERE/fw.sh" counters "$OUT" counters-after-tests.txt

# ---- step 1: init on m1, join m2 (controller, ingress) and m3 (worker)
ev m1 init-begin; s=$(date +%s.%N)
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | jget api_key >"$WORK/api_key"; chmod 600 "$WORK/api_key"
e=$(date +%s.%N); ev m1 init-end; echo "m1 init $(secs "$s" "$e")" >>"$OUT/timings.txt"; log "init m1: $(secs "$s" "$e") s"
active_count() { nca_on m1 machines 2>/dev/null | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin)["items"] if m["state"]=="active"))' 2>/dev/null || echo 0; }
join() { # machine peer role extra...
  local m=$1 p=$2 role=$3 want s e e2 d d2; shift 3
  want=$(( $(active_count) + 1 ))
  nca_on "$p" machine invite --role "$role" | jget value >"$WORK/token.tmp"
  ev "$m" join-begin; s=$(date +%s.%N)
  nca_on "$m" join --peer "$(ip_of "$p"):7400" --token-stdin --advertise "$(ip_of "$m"):7400" "$@" <"$WORK/token.tmp" >/dev/null
  e=$(date +%s.%N); ev "$m" join-return
  for _ in $(seq 240); do [ "$(active_count)" -ge "$want" ] && break; sleep 0.25; done
  e2=$(date +%s.%N); ev "$m" join-active; rm -f "$WORK/token.tmp"
  d=$(secs "$s" "$e"); d2=$(secs "$s" "$e2"); echo "$m join-returns $d" >>"$OUT/timings.txt"; echo "$m join-active $d2" >>"$OUT/timings.txt"
  log "join $m: command returned after $d s, listed active after $d2 s (load $(cut -d' ' -f1 /proc/loadavg))"
  bound "$d2" || fail "join of $m took $d2 s until active (> 30)"
}
join m2 m1 controller --ingress
join m3 m2 worker
nca_on m1 machines >"$OUT/machines-3.json"
python3 - "$OUT/machines-3.json" <<'PY' | tee -a "$OUT/run.log"
import json, sys
items = json.load(open(sys.argv[1]))["items"]
act = [m for m in items if m["state"] == "active"]
ok = len(items) == 3 and len(act) == 3
cloud = {(m.get("cloud"), m.get("zone"), m.get("instance_id"), m.get("instance_type")) for m in items}
print(f"STEP 1 init-and-join: {'PASS' if ok else 'FAIL'} {len(act)} of {len(items)} machines active; roles {[(m['id'][-2:], m['role'], m['ingress']) for m in items]}; cloud, zone, instance_id, instance_type of every machine: {sorted(map(str, cloud))}")
sys.exit(0 if ok else 1)
PY
[ "${PIPESTATUS[0]}" = 0 ] || fail "step 1"

# ---- steps 2, 3, 5, 8 from the client container
for ph in s2 s3 s5 s8; do
  ev - "$ph-begin"
  CX_TIMEOUT=900 ~/nca123/bin/live client m2 python3 - "$ph" <"$HERE/steps.py" 2>&1 | tee -a "$OUT/run.log" "$OUT/steps.log"
  [ "${PIPESTATUS[0]}" = 0 ] || fail "step $ph"
  ev - "$ph-end"
done

# ---- a fourth machine: the daemon start and the join (controller)
start_daemon m4
join m4 m1 controller
nca_on m1 machines >"$OUT/machines-4.json"
CX_TIMEOUT=300 ~/nca123/bin/live client m2 python3 - again <"$HERE/steps.py" 2>&1 | tee -a "$OUT/run.log" "$OUT/steps.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "recheck after the join"
bash "$HERE/fw.sh" counters "$OUT" counters-after-join.txt

# ---- nca restart on m2 (a controller with ingress; three voters now), timed until `nca status` answers and the cluster answers
c=$(ctr m2)
ev m2 restart-begin; s=$(date +%s.%N)
docker exec "$c" nca restart >>"$OUT/run.log" 2>&1
for _ in $(seq 240); do docker exec "$c" nca status >/dev/null 2>&1 && docker exec "$c" nca --json cluster status >/dev/null 2>&1 && break; sleep 0.25; done
e=$(date +%s.%N); ev m2 restart-ready; d=$(secs "$s" "$e"); echo "m2 restart $d" >>"$OUT/timings.txt"
log "restart m2: $d s (load $(cut -d' ' -f1 /proc/loadavg))"
bound "$d" || fail "restart of m2 took $d s (> 30)"
sleep 20
CX_TIMEOUT=300 ~/nca123/bin/live client m1 python3 - again <"$HERE/steps.py" 2>&1 | tee -a "$OUT/run.log" "$OUT/steps.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "recheck after the restart"

# ---- hold until MIN_WINDOW after the first start and 120 s after the last start or join
LAST=$(date +%s.%N)
while true; do
  t=$(date +%s.%N)
  ok=$(python3 -c 'import sys; f,l,t,w=map(float,sys.argv[1:5]); print(1 if t-f>=w and t-l>=120 else 0)' "$T_FIRST" "$LAST" "$t" "$MIN_WINDOW")
  [ "$ok" = 1 ] && break
  sleep 10
done
CX_TIMEOUT=300 ~/nca123/bin/live client m1 python3 - again <"$HERE/steps.py" 2>&1 | tee -a "$OUT/run.log" "$OUT/steps.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "final recheck"
ev - run-end
T_END=$(date +%s.%N)
log "the cluster ran $(secs "$T_FIRST" "$T_END") s from the first daemon start to the end (load $(cut -d' ' -f1 /proc/loadavg))"
echo "run-seconds $(secs "$T_FIRST" "$T_END")" >>"$OUT/timings.txt"
echo "end: $(uptime)" >>"$OUT/uptime.txt"

# ---- logs
bash "$HERE/fw.sh" counters "$OUT" counters-end.txt
bash "$HERE/fw.sh" capture stop "$OUT"
cp "$FIX/sink.jsonl" "$OUT/sink.jsonl"; cp "$FIX/recv.jsonl" "$OUT/recv.jsonl"
for m in m1 m2 m3 m4; do docker exec "$(ctr "$m")" journalctl -u nca --no-pager -o short-iso-precise 2>/dev/null | gzip -9 >"$OUT/journal-nca-$m.log.gz"; done
nca_on m1 machines >"$OUT/machines-end.json"
log "run.sh finished with status $RC"
exit $RC
