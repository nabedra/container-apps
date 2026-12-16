#!/usr/bin/env bash
# COR-004 second attempt, the join sentences, on a live cluster of Docker machines (live prepare, m1 to m3 enrolled,
# m4 installed and uninitialised). Environment as for the live tool: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE.
#   join-live.sh OUTDIR [product|control]
# product: case A (m4 with Docker stopped) and case B (m4 behind the API 1.24 proxy): refused join, then restored.
# control: the binary on m4 is the one whose check_host returns success: case A only, which must fail the checks.
# The join token is held in a shell variable and piped to nca; it is never printed or written. nca join prints
# nothing secret, but its stdout is counted only.
set -u
export LC_ALL=C
OUT=${1:?outdir}; MODE=${2:-product}; CASES=${CASES:-AB}
mkdir -p "$OUT"; : > "$OUT/results.txt"; : > "$OUT/case.log"
LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}; export LIVE_WORK
CASE_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source ~/nca123/${LIVE_CLONE:?}/docs/testing/1.2.0/daemon/helpers/shared/live.sh
set +e +o pipefail
FAILS=0
P=$LIVE_PREFIX
PROXY_SOCK=/run/apiproxy.sock; REAL_SOCK=/var/run/docker.sock
log() { printf '[%s load %s] %s\n' "$(date +%T)" "$(cut -d' ' -f1-3 /proc/loadavg)" "$*" | tee -a "$OUT/case.log"; }
expect() { if [ "$2" = 0 ]; then echo "CHECK PASS $1: $3" | tee -a "$OUT/results.txt" "$OUT/case.log"
  else echo "CHECK FAIL $1: $3" | tee -a "$OUT/results.txt" "$OUT/case.log"; FAILS=$((FAILS + 1)); fi; }
m4() { docker exec "$P-m4" "$@"; }
list() { nca_on m1 machines --json 2>/dev/null | python3 -c 'import json,sys; print(sorted((m["id"], m["state"]) for m in json.load(sys.stdin)["items"]))'; }
snap4() { m4 bash -c 'find /etc/nca /var/lib/nca /run/nca -printf "%p %y\n" | sort; ip -br link | cut -d" " -f1 | grep -E "^(nca|nca-wg|nca0)" | tr "\n" " "; docker ps -a --format "{{.Names}}" 2>&1 | head -c 200 | tr "\n" " "'; }
wait_docker4() { for _ in $(seq 60); do m4 timeout 10 docker info >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
wait_sock4() { for _ in $(seq 60); do m4 test -S /run/nca/nca.sock && m4 timeout 10 nca status --json >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
new_token() { TOKEN=$(nca_on m1 machine invite --role worker | python3 "$HERE/lj.py" get value); }
join_run() { # join_run LABEL: the join on m4 with $TOKEN; RC, SECS, stderr in LABEL.err, stdout counted
  local label=$1 t0=$EPOCHREALTIME
  printf '%s\n' "$TOKEN" | docker exec -i "$P-m4" nca join --peer "$(ip_of m1):7400" --token-stdin \
    --advertise "$(ip_of m4):7400" 2>"$OUT/$label.err" | wc -c > "$OUT/$label.stdout-bytes"
  RC=${PIPESTATUS[1]}
  SECS=$(awk -v a="$t0" -v b="$EPOCHREALTIME" 'BEGIN{printf "%.2f", b-a}')
  log "$label: exit $RC after $SECS s, stdout $(cat "$OUT/$label.stdout-bytes") bytes, stderr: $(tr '\n' '|' < "$OUT/$label.err" | head -c 700)"
}
refused_join() { # refused_join LABEL NAME PATTERN
  local label=$1 name=$2 pat=$3 lines
  lines=$(grep -c '' "$OUT/$label.err")
  expect "$name exits 1" $([ "$RC" = 1 ]; echo $?) "exit $RC after $SECS s"
  expect "$name stderr is one line starting with error:" $([ "$lines" = 1 ] && head -1 "$OUT/$label.err" | grep -q '^error: '; echo $?) "$lines line(s): $(head -c 600 "$OUT/$label.err")"
  expect "$name stderr names the item ($pat)" $(grep -qE "$pat" "$OUT/$label.err"; echo $?) "pattern $pat"
  expect "$name writes nothing on stdout" $([ "$(cat "$OUT/$label.stdout-bytes")" = 0 ]; echo $?) "$(cat "$OUT/$label.stdout-bytes") bytes"
}
ready4() { # four machines, all active, within 60 s of $1 (epoch seconds with fraction)
  local t0=$1 s ok=no
  for _ in $(seq 140); do
    if nca_on m1 machines --json | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(not (len(i)==4 and all(m["state"]=="active" for m in i)))'; then ok=yes; break; fi
    s=$(awk -v a="$t0" -v b="$EPOCHREALTIME" 'BEGIN{printf "%d", b-a}'); [ "$s" -ge 60 ] && break
    sleep 0.5
  done
  WAITED=$(awk -v a="$t0" -v b="$EPOCHREALTIME" 'BEGIN{printf "%.1f", b-a}')
  [ "$ok" = yes ] && awk -v w="$WAITED" 'BEGIN{exit !(w<=60)}'
}
reset_m4() { # leave, remove, purge, install: m4 is a fresh uninitialised machine again
  local id
  id=$(m4 nca status --json | grep -o '"machine": *"[0-9a-f]*"' | grep -o '[0-9a-f]\{16\}')
  log "reset m4 (machine $id): leave, remove, purge, install"
  m4 nca machine leave >/dev/null 2>&1
  for _ in $(seq 30); do nca_on m1 machine remove "$id" >/dev/null 2>&1 && break; sleep 1; done
  m4 nca uninstall --purge >/dev/null 2>&1
  m4 bash -c 'rm -f /etc/nca/config.json; systemctl stop cor004-apiproxy 2>/dev/null; systemctl reset-failed cor004-apiproxy 2>/dev/null; rm -f /run/apiproxy.sock'
  m4 nca install >/dev/null 2>&1; wait_sock4
}

log "start: join checks, mode $MODE, uptime: $(uptime)"
docker cp "$CASE_DIR/apiproxy.pl" "$P-m4:/opt/apiproxy.pl" 2>/dev/null || { m4 mkdir -p /opt; docker cp "$CASE_DIR/apiproxy.pl" "$P-m4:/opt/apiproxy.pl"; }
{ echo "binary on m4: $(m4 sha256sum /usr/local/bin/nca)"; m4 nca version; m4 docker version --format 'inner Docker server API {{.Server.APIVersion}}'; } > "$OUT/host.txt" 2>&1
cat "$OUT/host.txt" | tee -a "$OUT/case.log"
LIST0=$(list); log "machines on m1 before: $LIST0"
expect "premise: three active machines before" $([ "$(echo "$LIST0" | grep -o "'active'" | wc -l)" = 3 ]; echo $?) "$LIST0"
m4 nca status --json > "$OUT/m4-status-before.json" 2>&1
expect "premise: m4 is uninitialised" $(grep -q '"initialised": false' "$OUT/m4-status-before.json"; echo $?) "m4 status --json"

if [[ $CASES == *A* ]]; then
# ---------------------------------------------------------------- case A: m4 with its Docker Engine stopped
log "case A: m4, Docker Engine stopped"
new_token
m4 systemctl stop docker.service docker.socket
expect "premise A: m4's Docker is stopped" $(! m4 timeout 10 docker info >/dev/null 2>&1; echo $?) "docker info fails"
snap4 > "$OUT/A-snap-before.txt"
join_run A-join-refused
refused_join A-join-refused "join (Docker stopped)" 'Docker Engine is not reachable'
LISTA=$(list); log "machines on m1 after the refused join: $LISTA"
expect "join (Docker stopped): the machine list is unchanged" $([ "$LISTA" = "$LIST0" ]; echo $?) "$LISTA"
m4 nca status --json > "$OUT/A-m4-status-after-refusal.json" 2>&1
expect "join (Docker stopped): m4 is still uninitialised" $(grep -q '"initialised": false' "$OUT/A-m4-status-after-refusal.json"; echo $?) "m4 status --json"
snap4 > "$OUT/A-snap-after.txt"
expect "join (Docker stopped): nothing changed on m4's disk" $(diff -q "$OUT/A-snap-before.txt" "$OUT/A-snap-after.txt" >/dev/null; echo $?) "$(diff "$OUT/A-snap-before.txt" "$OUT/A-snap-after.txt" | head -c 400 | tr '\n' '|')"
if [ "$MODE" = product ]; then
  m4 systemctl start docker.socket docker.service; wait_docker4
  expect "premise A: m4's Docker is back" $? "docker info"
  T0=$EPOCHREALTIME
  join_run A-join-again
  expect "join (Docker restored) with the same token exits 0 (the token was not used up)" $([ "$RC" = 0 ]; echo $?) "exit $RC after $SECS s"
  ready4 "$T0"; expect "join (Docker restored): four active machines within 60 s of the join" $? "after $WAITED s: $(list)"
  nca_on m1 machines --json > "$OUT/A-machines-after-success.json" 2>&1

fi
fi
if [ "$MODE" = product ] && [[ $CASES == *B* ]]; then
  # ------------------------------------------------------------ case B: m4 behind the API 1.24 proxy
  [[ $CASES == *A* || -n ${RESET_FIRST:-} ]] && reset_m4
  LIST0=$(list); log "case B: machines on m1 before: $LIST0"
  expect "premise B: three active machines before" $([ "$(echo "$LIST0" | grep -o "'active'" | wc -l)" = 3 ]; echo $?) "$LIST0"
  new_token
  m4 systemd-run --quiet --unit=cor004-apiproxy perl /opt/apiproxy.pl "$PROXY_SOCK" "$REAL_SOCK"; sleep 2
  m4 bash -c "printf '{\"docker_socket\":\"$PROXY_SOCK\"}\n' > /etc/nca/config.json; systemctl restart nca"; wait_sock4
  V=$(m4 curl -s --unix-socket "$PROXY_SOCK" -i http://localhost/_ping | sed -n 's/^[Aa]pi-[Vv]ersion: *//p' | tr -d '\r')
  expect "premise B: the socket in the nca config reports API 1.24" $([ "$V" = 1.24 ]; echo $?) "Api-Version $V (the real socket: $(m4 curl -s --unix-socket $REAL_SOCK -i http://localhost/_ping | sed -n 's/^[Aa]pi-[Vv]ersion: *//p' | tr -d '\r'))"
  snap4 > "$OUT/B-snap-before.txt"
  join_run B-join-refused
  refused_join B-join-refused "join (API 1.24)" 'reports API 1\.24'
  LISTB=$(list); log "machines on m1 after the refused join: $LISTB"
  expect "join (API 1.24): the machine list is unchanged" $([ "$LISTB" = "$LIST0" ]; echo $?) "$LISTB"
  m4 nca status --json > "$OUT/B-m4-status-after-refusal.json" 2>&1
  expect "join (API 1.24): m4 is still uninitialised" $(grep -q '"initialised": false' "$OUT/B-m4-status-after-refusal.json"; echo $?) "m4 status --json"
  snap4 > "$OUT/B-snap-after.txt"
  expect "join (API 1.24): nothing changed on m4's disk" $(diff -q "$OUT/B-snap-before.txt" "$OUT/B-snap-after.txt" >/dev/null; echo $?) "$(diff "$OUT/B-snap-before.txt" "$OUT/B-snap-after.txt" | head -c 400 | tr '\n' '|')"
  m4 bash -c "printf '{\"docker_socket\":\"$REAL_SOCK\"}\n' > /etc/nca/config.json; systemctl restart nca"; wait_sock4
  T0=$EPOCHREALTIME
  join_run B-join-again
  expect "join (API restored) with the same token exits 0 (the token was not used up)" $([ "$RC" = 0 ]; echo $?) "exit $RC after $SECS s"
  ready4 "$T0"; expect "join (API restored): four active machines within 60 s of the join" $? "after $WAITED s: $(list)"
  nca_on m1 machines --json > "$OUT/B-machines-after-success.json" 2>&1
fi
echo "RESULT join $MODE fails=$FAILS" | tee -a "$OUT/results.txt" "$OUT/case.log"
[ "$FAILS" = 0 ]
