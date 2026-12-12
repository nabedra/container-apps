#!/usr/bin/env bash
# Second set of live checks of the beta-blocker records that only real machines can show (docs/testing/
# BETA-BLOCKERS.md, decisions 50 to 52, and the coverage maps u1 to u7). It continues scripts/live/blockers.sh:
# the same style, one verdict line per criterion:
#
#   PASS <record id> <criterion and what was measured>
#   FAIL <record id> <what was measured>
#   NOTE <record id> <what this run does not show>
#
# Exit status is the number of FAIL lines. Every PASS comes from a comparison made in this script; a check
# whose measurement came back empty is a FAIL, never a PASS. Diagnostics: target/live/blockers2/blockers2.log
# (no key, token or secret value is written to it).
#
#   scripts/live/blockers2.sh             start four machines, enrol them and run every step
#   scripts/live/blockers2.sh --attach    run on the machines of an earlier LIVE_KEEP=1 run
#   BLK2_ONLY="ROUTES SIGNALS" scripts/live/blockers2.sh   run only those steps (a --attach cluster is needed
#                                         for a step that needs the apps of an earlier step)
#
# The cluster (three machines enrolled, one fresh spare, so every step that needs a fresh machine has one):
#   m1 `nca init` (ingress); m2 controller --ingress; m3 worker; m4 installed and not initialised (the spare).
#   A step that uses m3 or m4 for a second cluster or a fresh joiner puts them back before it ends.
#
# Steps, in the order of the coverage maps (u7 demo path, u6 carried, u1 deploy, u4 volumes):
#   INIT      COR-007, COR-201     the key `nca init` prints, its use from the host over TLS, `nca token list`
#   LIFE      COR-034, COR-036, COR-037, COR-066, COR-018 (exit within 2 s of SIGTERM, the leave of m3)
#   SIGNALS   COR-213, COR-037     SIGTERM then SIGKILL at 30 s; the stop gate (decision 55): withdrawal to SIGTERM, requests after SIGTERM
#   ROLL      COR-082              three rolling updates at 50 requests per second per ingress machine
#   LOGS      COR-062              a 60 s follow through another machine, a 16 KiB line, scale 0 ends it
#   ROUTES    COR-079              port 80 of every ingress machine, longest path, a non-ingress machine
#   NETWORK   RES-007              no orphan of a removed app or connection in DNS, ingress, nft, routes
#   PROBES    COR-212              the probe target, codes, time-out, readiness gating
#   BACKUP    COR-124              a backup under write load, restored on the spare, no pod restarted
#   RESTORE   EDGE-030, EDGE-003, SEC-002, SEC-004, EDGE-031, REC-028   the restore, join and token checks
#   VOLUMES   REC-020, COR-315     64 MiB, a daemon restart, a machine restart and a runtime restart, three times
#   STATUS    FT-036               `nca status` of a cut-off member, the last known leader and the age
#   STRESS    FT-006               ten minutes of full-load pods, one status read and one write per second
#
# Environment: NCA_BIN (default daemon/target/release/nca, a prebuilt release binary; this script does not
# build), LIVE_KEEP=1 (leave the machines up), LIVE_PREFIX (nca-blk2), LIVE_SUBNET_PREFIX (172.31.248),
# LIVE_CPUS (2), LIVE_MEMORY (2g), STRESS_SECONDS (600).
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
LIVE_PREFIX=${LIVE_PREFIX:-nca-blk2}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.248}
LIVE_MEMORY=${LIVE_MEMORY:-2g}
WORK=${WORK:-$ROOT/target/live/blockers2}
LOG=$WORK/blockers2.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
mkdir -p "$WORK"
if [ "$MODE" != --attach ]; then : >"$LOG"; fi
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
MACHINES=(m1 m2 m3 m4)
CONTROLLERS="m1 m2"
INGRESS_IPS="$(ip_of m1) $(ip_of m2)"
MIB=1048576
KEY_FILE=$WORK/api_key
CTX_HOME=$WORK/home
STRESS_SECONDS=${STRESS_SECONDS:-600}

BLK_FAIL=0
BLK_SEEN=0
declare -A BLK_OK=()

cleanup() {
	jobs -p | xargs -r kill 2>/dev/null
	if [ "$MODE" = --attach ] || [ "${LIVE_KEEP:-0}" = 1 ]; then
		log "machines left running"
	else
		teardown
	fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ── verdict lines ───────────────────────────────────────────────────────────────────────────

pass() {
	printf 'PASS %s %s\n' "$1" "$2"
	log "PASS $1 $2"
	BLK_SEEN=$((BLK_SEEN + 1))
}
fail() {
	printf 'FAIL %s %s\n' "$1" "$2"
	log "FAIL $1 $2"
	BLK_SEEN=$((BLK_SEEN + 1))
	BLK_FAIL=$((BLK_FAIL + 1))
}
note() {
	printf 'NOTE %s %s\n' "$1" "$2"
	log "NOTE $1 $2"
}
# verdict ID OK(0|1) TEXT: PASS when OK is 1, else FAIL.
verdict() { if [ "$2" = 1 ]; then pass "$1" "$3"; else fail "$1" "$3"; fi; }

# blk NAME NEEDS FUNCTION: run a step; a step that prints no verdict is a FAIL. BLK2_ONLY lists the steps to run.
blk() {
	local id=$1 needs=$2 fn=$3 r before
	if [ -n "${BLK2_ONLY:-}" ]; then
		case " $BLK2_ONLY " in *" $id "*) needs="" ;; *) return ;; esac
	fi
	for r in $needs; do
		if [ -z "${BLK_OK[$r]:-}" ]; then
			fail "$id" "not run: step $r did not finish"
			return
		fi
	done
	log "--- step $id"
	printf 'STEP %s\n' "$id"
	before=$BLK_SEEN
	if "$fn"; then BLK_OK[$id]=1; fi
	if [ "$BLK_SEEN" = "$before" ]; then fail "$id" "the step printed no verdict"; fi
}

# ── helpers ─────────────────────────────────────────────────────────────────────────────────

on_m() { local m=$1 f=$2; mx "$m" sh -c "cat > /tmp/$f"; }
on_m1() { on_m m1 "$1"; }
# nca_q ARGS...: the CLI on a controller that answers (m1 first), JSON.
nca_q() {
	local m
	for m in $CONTROLLERS; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1 </dev/null; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
app_stopped() { nca_q app status "$1" | python3 "$HERE/lj.py" app-stopped; }
machines_ready() { nca_q machines | python3 "$HERE/lj.py" machines-ready "$1"; }
machine_id_of() { nca_q machines | python3 "$HERE/lj.py" machine-id "$(ip_of "$1"):7400"; }
app_gone() { ! nca_q app get "$1" >/dev/null 2>&1; }
cluster_rev() { nca_q cluster status | python3 "$HERE/lj.py" get revision; }
gen_of() { nca_q app status "$1" | python3 "$HERE/lj.py" get generation; }

# deploy_json FILE-ON-M1 [WAIT_S]: nca app deploy -f on m1.
deploy_file() {
	if [ -n "${2:-}" ]; then MX_TIMEOUT=$(($2 + 60)) nca_on m1 app deploy -f "/tmp/$1" --wait "${2}s"; else nca_on m1 app deploy -f "/tmp/$1"; fi
}
# mkdeploy ID WAIT_S MKAPP-FLAGS...: build the app JSON with mkapp.py, deploy it with --wait.
mkdeploy() {
	local id=$1 wait=$2
	shift 2
	python3 "$HERE/mkapp.py" "$id" "$@" | on_m1 "b2-$id.json" && deploy_file "b2-$id.json" "$wait" >>"$LOG" 2>&1
}
# mkdeploy_pathed ID PATH WAIT_S MKAPP-FLAGS...: the same, then the first route's path replaced by PATH.
mkdeploy_pathed() {
	local id=$1 path=$2 wait=$3
	shift 3
	python3 "$HERE/mkapp.py" "$id" "$@" | python3 -c 'import json,sys; d=json.load(sys.stdin); d["routes"][0]["path"]=sys.argv[1]; print(json.dumps(d))' "$path" | on_m1 "b2-$id.json" &&
		deploy_file "b2-$id.json" "$wait" >>"$LOG" 2>&1
}

# A pod that serves "ID-<hostname> VER" on 8080 and handles SIGTERM as asked.
#   trap:   exits 0 within a moment of SIGTERM
#   ignore: ignores SIGTERM (so only SIGKILL ends it)
web_cmd() { # ID VER MODE(trap|ignore)
	case $3 in
	trap2) printf 'mkdir -p /www; echo %s-$(hostname)-$(cut -c1-8 /proc/sys/kernel/random/uuid) %s > /www/index.html; httpd -p 8080 -h /www; trap "sleep 2; exit 0" TERM; while true; do sleep 1 & wait $!; done' "$1" "$2" ;;
	trap) printf 'mkdir -p /www; echo %s-$(hostname)-$(cut -c1-8 /proc/sys/kernel/random/uuid) %s > /www/index.html; httpd -p 8080 -h /www; trap "exit 0" TERM; while true; do sleep 1 & wait $!; done' "$1" "$2" ;;
	*) printf 'mkdir -p /www; echo %s-$(hostname)-$(cut -c1-8 /proc/sys/kernel/random/uuid) %s > /www/index.html; trap "" TERM; httpd -p 8080 -h /www; while true; do sleep 1; done' "$1" "$2" ;;
	esac
}

# hnca ARGS...: the CLI on the host, through the context "b2" (TLS and the init key).
hnca() { HOME=$CTX_HOME timeout 120 "$NCA_BIN" --context b2 --json "$@" 2>>"$LOG"; }
# sdk_host CODE [ENDPOINT_MACHINE]: Python and the SDK source on the host (stdlib only), endpoint and key in the
# environment; stdout returned.
sdk_host() {
	printf '%s\n' "$1" | env PYTHONPATH="$ROOT/sdk/python/src" PYTHONDONTWRITEBYTECODE=1 \
		"NCA_ENDPOINT=https://$(ip_of "${2:-m1}"):7400" "NCA_API_KEY=$(cat "$KEY_FILE")" python3 - 2>>"$LOG"
}

# container events of every machine, kept inside the machine (nanosecond stamps):
#   "<TimeNano> <Action> <name> sig=<signal>"
events_start() {
	local m
	for m in "${MACHINES[@]}"; do
		mx "$m" sh -c 'pkill -f "docker events" ; rm -f /root/events.log; true' >/dev/null 2>&1 </dev/null
		docker exec -d "$(ctr "$m")" sh -c 'docker events --filter type=container --format "{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}} sig={{.Actor.Attributes.signal}}" > /root/events.log 2>&1'
	done
}
# ev_line M NAME ACTION [SIGNAL]: the nanosecond stamps of the matching events on M, one per line.
ev_times() {
	mx "$1" awk -v n="$2" -v a="$3" -v s="${4:-}" '$3 == n && $2 == a && (s == "" || $4 == "sig=" s) { print $1 }' /root/events.log </dev/null
}
now_ns() { date +%s%N; }
# mono_ms: milliseconds on the monotonic clock (the WSL wall clock steps).
mono_ms() { awk '{ printf "%d", $1 * 1000 }' /proc/uptime; }
# machines_up N: N machines are joined and reachable (active or draining: a drained machine stays draining).
machines_up() { nca_q machines | python3 "$HERE/lj.py" machines-up "$1"; }

# nca-labelled containers of M: "<id> <app/main/slot> <allocated_at> <generation> <name>".
ctns_on() {
	mx "$1" docker ps --filter label=nca.op=instance --format '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.allocated_at"}} {{.Label "nca.generation"}} {{.Names}}' </dev/null 2>/dev/null
}
# ctn_ids APP: "machine id" of every running container of APP on every machine.
ctn_ids() {
	local m
	for m in "${MACHINES[@]}"; do
		machine_running "$m" || continue
		ctns_on "$m" | awk -v m="$m" -v a="$1/" 'index($2, a) == 1 { print m, $1 }'
	done
}
# listed_vs_running APP...: for each running machine, the set of containers of these apps equals the set the
# pod list assigns to it ("app:slot:allocated_at"). Prints the differences, nothing when equal.
listed_vs_running() {
	local m a mid
	rm -f "$WORK"/lvr-*.txt
	for a in "$@"; do nca_q app pods "$a" >"$WORK/lvr-pods-$a.json" 2>>"$LOG" || { echo "pods of $a: list failed"; return 0; }; done
	for m in "${MACHINES[@]}"; do
		machine_running "$m" || continue
		mid=$(machine_id_of "$m" 2>/dev/null) || continue
		ctns_on "$m" >"$WORK/lvr-ctns-$m.txt"
		python3 - "$m" "$mid" "$WORK" "$@" <<'PY'
import json, sys
m, mid, work, apps = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
listed = set()
for a in apps:
    for p in json.load(open(f"{work}/lvr-pods-{a}.json"))["items"]:
        if p["machine_id"] == mid and p["status"] in ("ready", "running", "starting", "pulling", "pending", "draining"):
            listed.add(p["id"])
running = set()
for line in open(f"{work}/lvr-ctns-{m}.txt"):
    f = line.split()
    if len(f) >= 3 and f[1].split("/")[0] in apps:
        app, _, slot = f[1].split("/")
        running.add(f"{app}:{slot}:{f[2]}")
extra, missing = sorted(running - listed), sorted(listed - running)
if extra or missing:
    print(f"{m}: running but not listed {extra}; listed but not running {missing}")
PY
	done
}
# ready_count APP: the app's ready_pods now.
ready_count() { nca_q app status "$1" | python3 "$HERE/lj.py" get ready_pods; }

# ── setup ───────────────────────────────────────────────────────────────────────────────────

join_blk2() { # M ROLE [FLAGS]: invite on m1, join M through m1
	local m=$1 role=$2 out join
	shift 2
	out=$(nca_on m1 machine invite --role "$role") || { log "invite --role $role failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" "$@" >>"$LOG"
}

setup_machines() {
	local m t0 out key
	[ -x "$NCA_BIN" ] || { log "NCA_BIN=$NCA_BIN is not an executable (this script does not build)"; return 1; }
	teardown
	build_machine_image || return 1
	pull_and_save_images || return 1
	start_machines || return 1
	prepare_machines || return 1
	rm -f "$WORK/images.tar"
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || return 1
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	events_start
	t0=$(now_ms)
	# the key is kept in a 0600 file, never in the log
	(umask 077 && MX_TIMEOUT=180 nca_on m1 init --name prod --advertise "$(ip_of m1):7400" >"$WORK/init.json" 2>>"$LOG") || return 1
	INIT_MS=$(($(now_ms) - t0))
	nca_on m1 cluster status >"$WORK/status-after-init.json" 2>>"$LOG"
	INIT_STATUS_MS=$(($(now_ms) - t0))
	(umask 077 && python3 "$HERE/lj.py" get api_key <"$WORK/init.json" >"$KEY_FILE") || return 1
	join_blk2 m2 controller --ingress || return 1
	join_blk2 m3 worker || return 1
	wait_until 120 "3 machines active" machines_ready 3 || return 1
	mkdir -p "$CTX_HOME"
	HOME=$CTX_HOME "$NCA_BIN" context add b2 --endpoint "$(ip_of m1):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1 || return 1
	hnca machines >/dev/null || return 1
}

# ── INIT: COR-007 and COR-201 ───────────────────────────────────────────────────────────────

step_init() {
	local ok st dec n code
	# COR-007: within 30 s of init the status shows what the record lists
	st=$(python3 - "$WORK/status-after-init.json" "$INIT_STATUS_MS" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
bad = []
if d.get("name") != "prod": bad.append(f"name {d.get('name')!r}, want 'prod'")
if len(d.get("voter_ids", [])) != 1 or d.get("voter_ids", [None])[0] != d.get("leader_id"): bad.append(f"voters {d.get('voter_ids')} leader {d.get('leader_id')}")
for k, v in (("machine_count", 1), ("app_count", 0), ("pod_count", 0)):
    if d.get(k) != v: bad.append(f"{k}={d.get(k)}")
if d.get("quorum_available") is not True: bad.append("no quorum")
if not d.get("id"): bad.append("no cluster id")
print("; ".join(bad) if bad else "ok name=%s id=%s voters=1 leader=voter machines=1 apps=0 pods=0 quorum=true" % (d["name"], d["id"][:8]))
PY
)
	[ "${st%% *}" = ok ] && ok=1 || ok=0
	verdict COR-007 "$ok" "init finished in ${INIT_MS} ms; cluster status ${INIT_STATUS_MS} ms after the start: $st (limit 30000 ms)"
	[ "$INIT_STATUS_MS" -le 30000 ] || fail COR-007 "init plus status took ${INIT_STATUS_MS} ms (limit 30000)"
	# the key: decode it (COR-201 (1)): three parts, four metadata fields, version 1
	dec=$(python3 - "$KEY_FILE" <<'PY'
import base64, json, sys
key = open(sys.argv[1]).read().strip()
parts = key.split(".")
if len(parts) != 3 or parts[0] != "nca_v1":
    print("BAD parts=%d prefix=%s" % (len(parts), parts[0][:8])); sys.exit(0)
pad = lambda s: s + "=" * (-len(s) % 4)
meta = json.loads(base64.urlsafe_b64decode(pad(parts[1])))
secret = base64.urlsafe_b64decode(pad(parts[2]))
fields = sorted(meta)
good = fields == ["ca_certificate", "cluster_id", "token_id", "version"] and meta["version"] == 1 and len(secret) >= 16
print(("OK" if good else "BAD") + " fields=%s version=%s secret_bytes=%d" % (",".join(fields), meta.get("version"), len(secret)))
PY
)
	[ "${dec%% *}" = OK ] && ok=1 || ok=0
	verdict COR-201 "$ok" "the key nca init printed decodes: $dec"
	# COR-007: the key works from another host over TLS (the WSL host is not a machine of the cluster) and a made-up key does not
	n=$(hnca cluster status | python3 "$HERE/lj.py" get machine_count)
	[ "$n" = 3 ] && ok=1 || ok=0
	verdict COR-007 "$ok" "the init key used from the host over TLS (context, https://$(ip_of m1):7400): cluster status shows $n machines (want 3)"
	code=$(curl -ks -o /dev/null -m 5 -w '%{http_code}' -H "Authorization: Bearer nca_v1.$(printf '{"version":1}' | base64 -w0 | tr '+/' '-_' | tr -d =).AAAAAAAAAAAAAAAAAAAAAAAA" "https://$(ip_of m1):7400/v2/cluster/status")
	case $code in 401 | 403) ok=1 ;; *) ok=0 ;; esac
	verdict COR-007 "$ok" "a made-up key is refused: HTTP $code (want 401 or 403)"
	code=$(curl -ks -o /dev/null -m 5 -w '%{http_code}' -H "Authorization: Bearer $(sed 's/.$/X/' "$KEY_FILE")" "https://$(ip_of m1):7400/v2/cluster/status")
	case $code in 401 | 403) ok=1 ;; *) ok=0 ;; esac
	verdict COR-201 "$ok" "the init key with its last character changed is refused: HTTP $code (want 401 or 403; the record asks 30 of 30, this is 1)"
	# COR-201 (3) live: the token list shows no value and no secret
	local tl made
	(umask 077 && nca_on m1 token create --scope read >"$WORK/token-read.json" 2>>"$LOG")
	made=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("scope"), "value" if d.get("value") else "novalue", d.get("id"))' "$WORK/token-read.json" 2>>"$LOG")
	tl=$(nca_on m1 token list)
	python3 - "$tl" "$made" >"$WORK/tl.out" 2>&1 <<'PY' && ok=1 || ok=0
import json, sys
tl = json.loads(sys.argv[1])
items = tl["items"] if isinstance(tl, dict) else tl
made = sys.argv[2].split()
bad = [t["id"] for t in items if any(t.get(k) for k in ("value", "bootstrap", "secret", "hash"))]
mine = [t for t in items if t.get("id") == made[2]]
print(f"created a {made[0]} token ({made[1]} in the answer); nca token list shows {len(items)} tokens, {len(bad)} with a value, bootstrap, secret or hash; the new one listed: {bool(mine)}")
sys.exit(0 if made[1] == "value" and not bad and mine else 1)
PY
	verdict COR-201 "$ok" "$(tr '\n' ' ' <"$WORK/tl.out")"
	note COR-201 "not checked here: 30 issued keys with distinct secrets and one connection each, the state store holding only the secret's hash, a leader restart in between (in process: cor201_thirty_keys_are_listed_without_secrets_on_every_controller_after_a_leader_restart)"
	note COR-007 "not checked here: the install smoke on a fresh GitHub-hosted Ubuntu runner (an Actions job, no Docker machine can show it)"
	return 0
}


# ── request streams (request_stream.py, a new connection per request) ─────────────────────

# stream_start NAME HOSTS [PERIOD] [THREADS]: through every ingress machine, with the answer's first 40 characters.
stream_start() {
	local name=$1 hosts=$2 ips
	ips=$(printf '%s' "$INGRESS_IPS" | tr ' ' ',')
	rm -f "$WORK/$name.flow" "$WORK/$name.flow.stop" "$WORK/$name.flow.plan" "$WORK/$name.open-loop"
	if [ "${FLOW_OPEN_LOOP:-0}" = 1 ]; then touch "$WORK/$name.open-loop"; fi
	FLOW_BODY=1 FLOW_PERIOD=${3:-0.1} FLOW_THREADS=${4:-1} python3 "$HERE/request_stream.py" "$WORK/$name.flow" "$ips" "$hosts" ${FLOW_TIMEOUT:-2} >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/$name.pid"
	disown $!
}
stream_stop() {
	if [ -f "$WORK/$1.open-loop" ]; then
		python3 - "$WORK/$1.flow.stop" <<'PY'
import os
import sys
import time

path = sys.argv[1]
with open(path + ".tmp", "w") as stop:
    # Publish before the deadline so neither scheduler can start an extra slot.
    stop.write(str(time.monotonic() + 0.1))
os.replace(path + ".tmp", path)
PY
	else
		touch "$WORK/$1.flow.stop"
	fi
	if [ -f "$WORK/$1.pid" ]; then
		for _ in $(seq 1 100); do kill -0 "$(cat "$WORK/$1.pid")" 2>/dev/null || break; sleep 0.2; done
	fi
	rm -f "$WORK/$1.flow.stop" "$WORK/$1.pid" "$WORK/$1.open-loop"
}
# stream_sum NAME: "N total, F failed, S slower than 1 s" (a failure is any answer but 200).
stream_sum() {
	awk '{n++} $5 != 200 {f++} $5 == 200 && $6 > 1 {s++} END {printf "%d total, %d failed, %d slower than 1 s", n, f, s}' "$WORK/$1.flow"
}
stream_failed() { awk '$5 != 200 {f++} END {print f + 0}' "$WORK/$1.flow"; }
stream_total() { wc -l <"$WORK/$1.flow"; }

# term_report APP: for every container of APP seen in the events of every machine, "name machine sigterm_ns sigkill_ns die_ns"
# (empty when the event did not occur).
term_report() {
	local m
	for m in "${MACHINES[@]}"; do
		mx "$m" awk -v a="nca-$1-" '
			index($3, a) == 1 {
				if ($2 == "kill" && $4 == "sig=15" && !(($3) in t)) t[$3] = $1
				if ($2 == "kill" && $4 == "sig=9" && !(($3) in k)) k[$3] = $1
				if ($2 == "die" && !(($3) in d)) d[$3] = $1
				seen[$3] = 1
			}
			END { for (n in seen) print n, (n in t ? t[n] : "-"), (n in k ? k[n] : "-"), (n in d ? d[n] : "-") }' /root/events.log </dev/null | sed "s/^/$m /"
	done
}

# ── LIFE: COR-034, COR-036, COR-037, COR-066, COR-018 ────────────────────────────────────────

# the COR-066 sampler: every cycle (about 3 s) the apps, their pods and each machine's labelled containers
# are written to $WORK/snap/<n>.<kind>; analysed by life_analyse.
snap_start() {
	rm -rf "$WORK/snap"
	mkdir -p "$WORK/snap"
	(
		n=0
		while [ ! -e "$WORK/snap.stop" ]; do
			n=$((n + 1))
			{
				nca_q apps | python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))' >"$WORK/snap/$n.apps"
				for a in $(cat "$WORK/snap/$n.apps"); do
					nca_q app pods "$a" >"$WORK/snap/$n.pods.$a" 2>/dev/null
				done
				for m in "${MACHINES[@]}"; do
					machine_running "$m" && ctns_on "$m" >"$WORK/snap/$n.ctn.$m"
				done
			} 2>/dev/null
			date +%s%3N >"$WORK/snap/$n.done"
		done
	) >/dev/null 2>&1 &
	echo $! >"$WORK/snap.pid"
	disown $!
	rm -f "$WORK/snap.stop"
}
snap_stop() {
	touch "$WORK/snap.stop"
	if [ -f "$WORK/snap.pid" ]; then for _ in $(seq 1 100); do kill -0 "$(cat "$WORK/snap.pid")" 2>/dev/null || break; sleep 0.3; done; fi
	rm -f "$WORK/snap.stop" "$WORK/snap.pid"
}
# snap_analyse: COR-066's two checks over the snapshots: never two containers of one allocation, and a container of an
# app that still exists is listed by the pod list of its own snapshot or the next one. Prints "starts doubles unlisted snapshots".
snap_analyse() {
	python3 - "$WORK/snap" <<'PY'
import glob, json, os, re, sys
d = sys.argv[1]
ns = sorted({int(re.match(r"(\d+)\.done", os.path.basename(f)).group(1)) for f in glob.glob(d + "/*.done")})
def pods(n):
    out = {}
    try:
        for a in open(f"{d}/{n}.apps").read().split():
            try:
                out[a] = {p["id"] for p in json.load(open(f"{d}/{n}.pods.{a}"))["items"]}
            except Exception:
                pass
    except Exception:
        pass
    return out
seen, doubles, unlisted = set(), [], []
for i, n in enumerate(ns):
    here = pods(n)
    nxt = pods(ns[i + 1]) if i + 1 < len(ns) else {}
    prv = pods(ns[i - 1]) if i else {}
    owners = {}
    for f in glob.glob(f"{d}/{n}.ctn.*"):
        m = f.rsplit(".", 1)[1]
        for line in open(f):
            p = line.split()
            if len(p) < 4 or "/" not in p[1]:
                continue
            app, _, slot = p[1].split("/")
            ident = f"{app}:{slot}:{p[2]}"
            seen.add((ident, m, p[3]))
            owners.setdefault(ident, []).append(m)
            if app in here and ident not in here[app] and ident not in nxt.get(app, set()) and ident not in prv.get(app, set()):
                unlisted.append((n, m, ident))
    doubles += [(n, i, ms) for i, ms in owners.items() if len(ms) > 1]
print(len(seen), len(doubles), len(unlisted), len(ns), ("; ".join("%s x %s" % (i, ms) for _, i, ms in doubles[:3])), ("; ".join("%s on %s" % (i, m) for _, m, i in unlisted[:3])))
PY
}

app_json() { # ID SCALE CMD [extra mkapp flags...]  -> deploy with --wait 150
	local id=$1 scale=$2 cmd=$3
	shift 3
	mkdeploy "$id" 150 --image busybox:stable --scale "$scale" --cpu 0.05 --mem 48 --health / --cmd "$cmd" "$@"
}

ids_of() { ctn_ids "$1" | awk '{print $2}' | sort | tr '\n' ' '; }

# check_counts: cluster status machine, app and pod counts equal the lists (decision 54: pod_count counts what apps.pods lists).
check_counts() {
	local deadline=$((SECONDS + 60)) out
	while true; do
		out=$(python3 - "$(nca_q cluster status | tr -d '\n')" "$(nca_q apps | tr -d '\n')" "$(for a in $(nca_q apps | python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))'); do nca_q app pods "$a" | tr -d '\n'; echo; done)" <<'PY'
import json, sys
st, apps = json.loads(sys.argv[1]), json.loads(sys.argv[2])
n = sum(len(json.loads(l)["items"]) for l in sys.argv[3].splitlines() if l.strip())
print("%s %s %s" % (st.get("app_count") == len(apps["items"]), st.get("pod_count") == n, "apps %s/%s pods %s/%s" % (st.get("app_count"), len(apps["items"]), st.get("pod_count"), n)))
PY
)
		case $out in "True True "*) break ;; esac
		[ "$SECONDS" -ge "$deadline" ] && break
		sleep 3
	done
	case $out in "True True "*) pass COR-125 "live: cluster status counts equal the lists after the apps of step LIFE were removed (${out#True True })" ;; *) fail COR-125 "live: cluster status counts differ from the lists 60 s after the apps of step LIFE were removed (${out#* * })" ;; esac
}

step_life() {
	local ok i m out rev0 t0 gen0 ids0 ids1 db0 db1 min n
	snap_start
	# ---- COR-034: a two-app batch, no registry login, the client goes away
	for m in m1 m2 m3; do
		[ -n "$(mx "$m" docker images -q alpine </dev/null)" ] && { fail COR-034 "precondition: alpine:3.20 is already on $m, so a pull from the public registry cannot be shown"; }
	done
	[ "$(nca_q registry list | python3 "$HERE/lj.py" count)" = 0 ] || fail COR-034 "precondition: a registry login exists"
	rev0=$(cluster_rev)
	t0=$(now_ms)
	out=$(sdk_host '
import os
from nabedra_container_apps import Cluster, App, PodSpec
cmd = ["sh", "-c", "while true; do echo ok | nc -l -p 8080; done"]
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    d = c.deploy(App("a34", pod_spec=PodSpec("alpine:3.20", cpu=0.05, memory="48Mi", command=cmd), scale=3),
                 App("b34", pod_spec=PodSpec("alpine:3.20", cpu=0.05, memory="48Mi", command=cmd), scale=2))
    print(d.kind, d.revision, d.action)')
	log "COR-034 batch deploy: $out"
	wait_both34() { app_ready a34 3 && app_ready b34 2; }
	wait_until 120 "a34 x3 and b34 x2 ready" wait_both34 && ok=1 || ok=0
	n=$(($(now_ms) - t0))
	verdict COR-034 "$ok" "a two-app batch (3 + 2 pods, image alpine:3.20 from the public registry, no login) deployed with no further client action: all 5 pods ready after ${n} ms (limit 120000); deployment: $out"
	[ "$out" = "batch $((rev0 + 1)) created" ] && ok=1 || ok=0
	verdict COR-034 "$ok" "one revision for the batch: '$out' (cluster revision before: $rev0)"
	out=$(listed_vs_running a34 b34)
	[ -z "$out" ] && ok=1 || ok=0
	verdict COR-034 "$ok" "each machine's docker ps (labelled containers) equals the pods apps.pods assigns to it: ${out:-no difference}"
	out=$(for a in a34 b34; do nca_q app pods "$a"; done | python3 -c '
import json, sys
dec = json.JSONDecoder(); s = sys.stdin.read(); i = 0; pods = []
while i < len(s):
    while i < len(s) and s[i].isspace(): i += 1
    if i >= len(s): break
    o, i = dec.raw_decode(s, i); pods += o["items"]
bad = [p["id"] for p in pods if p["status"] != "ready" or "@sha256:" not in p["image"] or not p["machine_id"]]
print(len(pods), "pods,", len(bad), "not ready, unpinned or unplaced", " ".join(bad))
sys.exit(1 if bad or len(pods) != 5 else 0)') && ok=1 || ok=0
	verdict COR-034 "$ok" "apps.pods: $out"
	n=0
	for m in m1 m2 m3; do [ -n "$(mx "$m" docker images -q alpine </dev/null)" ] && n=$((n + 1)); done
	[ "$n" -ge 1 ] && ok=1 || ok=0
	verdict COR-034 "$ok" "alpine:3.20 was absent before and is present on $n machine(s) after (pulled by the machines with no registry login)"

	# ---- COR-036: restart replaces every pod once
	app_json w36 3 "$(web_cmd w36 1 trap)" --route w36.b2.test || { fail COR-036 "deploy of w36 failed"; return 1; }
	app_json db36 1 "$(web_cmd db36 1 trap)" || { fail COR-036 "deploy of db36 failed"; return 1; }
	ids0=$(ids_of w36)
	db0=$(ids_of db36)
	gen0=$(gen_of w36)
	rev0=$(cluster_rev)
	local spec0
	spec0=$(nca_q app status w36 | python3 "$HERE/lj.py" get revision)
	rm -f "$WORK/ready36.txt"
	(
		while [ ! -e "$WORK/ready36.stop" ]; do
			printf '%s %s\n' "$(now_ms)" "$(ready_count w36)" >>"$WORK/ready36.txt"
			sleep 0.5
		done
	) >/dev/null 2>&1 &
	local sampler=$!
	t0=$(now_ms)
	out=$(nca_on m1 app restart w36 | python3 "$HERE/lj.py" get action)
	wait_restarted() { [ "$(gen_of w36)" = "$((gen0 + 1))" ] && app_ready w36 3 && [ -z "$(comm -12 <(printf '%s\n' $ids0 | sort) <(ids_of w36 | tr ' ' '\n' | sort))" ] && [ "$(ctn_ids w36 | wc -l)" = 3 ]; }
	wait_until 180 "w36 restarted" wait_restarted && ok=1 || ok=0
	n=$(($(now_ms) - t0))
	touch "$WORK/ready36.stop"
	wait "$sampler" 2>/dev/null
	rm -f "$WORK/ready36.stop"
	ids1=$(ids_of w36)
	verdict COR-036 "$ok" "restart: action '$out'; generation $gen0 -> $(gen_of w36); 3 new container ids ($ids1) and none of the old ($ids0) on any machine after ${n} ms (limit 180000); old ids still running: $(comm -12 <(printf '%s\n' $ids0 | sort) <(printf '%s\n' $ids1 | tr ' ' '\n' | sort) | tr '\n' ' ')"
	[ "$out" = restarted ] && [ "$(nca_q app status w36 | python3 "$HERE/lj.py" get revision)" = "$spec0" ] && ok=1 || ok=0
	verdict COR-036 "$ok" "action is 'restarted' and the app's spec revision is unchanged ($spec0); cluster revision $rev0 -> $(cluster_rev)"
	db1=$(ids_of db36)
	[ "$db0" = "$db1" ] && ok=1 || ok=0
	verdict COR-036 "$ok" "db36's container id is unchanged ($db0 -> $db1)"
	min=$(awk '$2 ~ /^[0-9]+$/ {if (m == "" || $2 < m) m = $2; c++} END {print m, c}' "$WORK/ready36.txt")
	[ "${min%% *}" -ge 3 ] 2>/dev/null && ok=1 || ok=0
	verdict COR-036 "$ok" "ready_pods of w36 sampled every ~0.5 s during the restart: minimum ${min%% *} of 3 in ${min##* } samples"
	out=$(term_report w36 | awk '$3 != "-" && $5 != "-" { d = ($6 - $3) / 1e9; if (d > 2.0) bad++; n++; if (d > mx) mx = d } END { printf "%d containers with a SIGTERM and a die event, slowest %.2f s, %d over 2 s", n, mx, bad }')
	case $out in *" 0 over 2 s") ok=1 ;; *) ok=0 ;; esac
	[ "${out%% *}" -ge 3 ] 2>/dev/null || ok=0
	verdict COR-036 "$ok" "processes exit within 2 s of SIGTERM: $out"
	# both apps restarted
	local gw gd
	gw=$(gen_of w36)
	gd=$(gen_of db36)
	ids0="$(ids_of w36) $(ids_of db36)"
	nca_on m1 app restart w36 >>"$LOG" 2>&1 && nca_on m1 app restart db36 >>"$LOG" 2>&1
	wait_both_restarted() { [ "$(gen_of w36)" = "$((gw + 1))" ] && [ "$(gen_of db36)" = "$((gd + 1))" ] && app_ready w36 3 && app_ready db36 1; }
	wait_until 240 "both restarted" wait_both_restarted && ok=1 || ok=0
	ids1="$(ids_of w36) $(ids_of db36)"
	[ "$ok" = 1 ] && [ -z "$(comm -12 <(printf '%s\n' $ids0 | sort) <(printf '%s\n' $ids1 | sort))" ] || ok=0
	verdict COR-036 "$ok" "restart of both apps: generations $gw -> $(gen_of w36) and $gd -> $(gen_of db36), every container id changed (old: $ids0; new: $ids1)"
	note COR-036 "not checked here: the image given by digest on the spread over three machines (the pods are on $(for m in m1 m2 m3; do printf '%s=%s ' "$m" "$(ctns_on "$m" | grep -c ' w36/')"; done)), a persistent-volume app restarted one slot at a time, the negative control (a build that removes the old containers first)"

	# ---- COR-037: remove
	app_json a37 3 "$(web_cmd a37 1 trap)" || { fail COR-037 "deploy of a37 failed"; return 1; }
	app_json c37 3 "$(web_cmd c37 1 trap)" || { fail COR-037 "deploy of c37 failed"; return 1; }
	local on="" cur
	for m in m1 m2 m3; do [ "$(ctns_on "$m" | grep -c ' a37/')" -ge 1 ] && on="$on $m"; done
	[ "$(printf '%s' "$on" | wc -w)" = 3 ] && ok=1 || ok=0
	verdict COR-037 "$ok" "precondition: a37 has a container on each machine (on:${on:- none})"
	ids0=$(ids_of c37)
	cur=$(nca_q events --limit 1 | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; print(i[-1]["id"] if i else 0)')
	nca_q events --cursor 0 --limit 1000 >/dev/null 2>&1
	t0=$(now_ms)
	nca_on m1 app remove a37 >>"$LOG" 2>&1 || fail COR-037 "app remove a37 failed"
	wait_a37_gone() { [ "$(ctn_ids a37 | wc -l)" = 0 ]; }
	wait_until 60 "a37 containers gone" wait_a37_gone && ok=1 || ok=0
	n=$(($(now_ms) - t0))
	verdict COR-037 "$ok" "no machine lists a container of a37 after ${n} ms (limit 60000); docker ps -a of a37 left: $(for m in m1 m2 m3; do mx "$m" docker ps -a --filter name=nca-a37- -q </dev/null; done | wc -l)"
	nca_q app get a37 >/dev/null 2>&1 && ok=0 || ok=1
	verdict COR-037 "$ok" "nca app get a37 after the removal fails (not found)"
	[ "$(ids_of c37)" = "$ids0" ] && ok=1 || ok=0
	verdict COR-037 "$ok" "c37's container ids are unchanged ($ids0)"
	nca_q events --types app.deleted --limit 1000 | python3 -c '
import json, sys
n = [e for e in json.load(sys.stdin)["items"] if e.get("app_id") == "a37"]
sys.exit(0 if len(n) == 1 else 1)' && ok=1 || ok=0
	verdict COR-037 "$ok" "exactly one app.deleted event for a37 is listed"
	nca_on m1 app remove a37 >>"$LOG" 2>&1 && ok=1 || ok=0
	verdict COR-037 "$ok" "removing a37 a second time succeeds"
	out=$(term_report a37 | awk '$3 != "-" && $5 != "-" { d = ($6 - $3) / 1e9; if (d > 2.0) bad++; n++; if (d > mx) mx = d } END { printf "%d containers with a SIGTERM and a die event, slowest %.2f s, %d over 2 s", n, mx, bad }')
	case $out in *" 0 over 2 s") ok=1 ;; *) ok=0 ;; esac
	[ "${out%% *}" -ge 3 ] 2>/dev/null || ok=0
	verdict COR-037 "$ok" "processes exit within 2 s of SIGTERM: $out"
	# SIGKILL 30 s after SIGTERM for a process that ignores SIGTERM
	app_json i37 1 "$(web_cmd i37 1 ignore)" || { fail COR-037 "deploy of i37 failed"; return 1; }
	nca_on m1 app remove i37 >>"$LOG" 2>&1
	wait_i37_gone() { [ "$(ctn_ids i37 | wc -l)" = 0 ]; }
	wait_until 90 "i37 gone" wait_i37_gone
	out=$(term_report i37 | awk '$3 != "-" && $4 != "-" { printf "%.2f", ($4 - $3) / 1e9 }')
	[ -n "$out" ] && awk -v d="$out" 'BEGIN { exit !(d >= 30.0 && d <= 32.0) }' && ok=1 || ok=0
	verdict COR-037 "$ok" "a process that ignores SIGTERM: SIGKILL ${out:-never} s after SIGTERM (want 30.0 to 32 s, never before 30)"
	note COR-037 "not checked here: the negative control (a build that deletes the committed rows without releasing the pods; the 'no container' wait is the control)"

	# ---- COR-018: a worker with pods leaves (nca machine leave on m3)
	app_json l18 6 "$(web_cmd l18 1 trap)" || { fail COR-018 "deploy of l18 failed"; return 1; }
	local id3 pods3 voters0 t_leave
	id3=$(machine_id_of m3)
	pods3=$(ctns_on m3 | grep -c ' l18/')
	voters0=$(nca_q cluster status | python3 -c 'import json,sys; print(" ".join(sorted(json.load(sys.stdin)["voter_ids"])))')
	[ "$pods3" -ge 2 ] && ok=1 || ok=0
	verdict COR-018 "$ok" "precondition: m3 (not a voter) hosts $pods3 ready l18 pods before it leaves"
	t_leave=$(now_ms)
	MX_TIMEOUT=300 mx m3 nca machine leave >>"$LOG" 2>&1 </dev/null || fail COR-018 "nca machine leave on m3 failed"
	wait_m3_absent() { ! nca_q machines | python3 -c 'import json,sys; sys.exit(0 if any(m["id"]==sys.argv[1] for m in json.load(sys.stdin)["items"]) else 1)' "$id3"; }
	wait_until 120 "m3 gone" wait_m3_absent && ok=1 || ok=0
	n=$(($(now_ms) - t_leave))
	verdict COR-018 "$ok" "m3 is absent from the machine list ${n} ms after the leave command started (limit 120000)"
	nca_on m1 machine get "$id3" >/dev/null 2>&1 && ok=0 || ok=1
	verdict COR-018 "$ok" "machine get of the leaver fails (not found) through m1; through m2: $(nca_on m2 machine get "$id3" >/dev/null 2>&1 && echo found || echo not-found)"
	wait_l18_back() { app_ready l18 6; }
	wait_until 120 "l18 x6 ready elsewhere" wait_l18_back && ok=1 || ok=0
	verdict COR-018 "$ok" "l18 has its 6 ready pods again on the remaining machines"
	[ "$(nca_q cluster status | python3 -c 'import json,sys; print(" ".join(sorted(json.load(sys.stdin)["voter_ids"])))')" = "$voters0" ] && ok=1 || ok=0
	verdict COR-018 "$ok" "the voter set is unchanged ($voters0)"
	[ "$(mx m3 docker ps -aq </dev/null | wc -l)" = 0 ] && machine_running m3 && ok=1 || ok=0
	verdict COR-018 "$ok" "docker ps -a on m3 lists $(mx m3 docker ps -aq </dev/null | wc -l) containers and the m3 container still runs"
	out=$(term_report l18 | awk -v m=m3 '$1 == m && $3 != "-" && $5 != "-" { d = ($6 - $3) / 1e9; if (d > 2.0) bad++; n++; if (d > mx) mx = d } END { printf "%d containers with a SIGTERM and a die event, slowest %.2f s, %d over 2 s", n, mx, bad }')
	case $out in *" 0 over 2 s") ok=1 ;; *) ok=0 ;; esac
	[ "${out%% *}" -ge 2 ] 2>/dev/null || ok=0
	verdict COR-018 "$ok" "the leaver's pods exit within 2 s of SIGTERM: $out"
	# m3 joins again (a worker, a new identity): the cluster is as it was
	mx m3 nca uninstall --purge >>"$LOG" 2>&1 </dev/null
	mx m3 nca install >>"$LOG" 2>&1 </dev/null
	wait_until 60 "socket on m3" mx m3 test -S /run/nca/nca.sock
	join_blk2 m3 worker && events_restart m3
	wait_until 120 "3 machines active" machines_ready 3
	note COR-018 "not checked here: 50 seeds, the freed pod block going to a fifth machine (in process), 'nca machine leave ID' (the 1.1.0 command takes no ID)"

	# ---- COR-066: the snapshots over the whole sequence
	for a in a34 b34 w36 db36 c37 l18; do nca_on m1 app remove "$a" >>"$LOG" 2>&1; done
	check_counts
	snap_stop
	out=$(snap_analyse)
	set -- $out
	[ "$2" = 0 ] && [ "$3" = 0 ] && [ "$1" -ge 20 ] && ok=1 || ok=0
	verdict COR-066 "$ok" "over the sequence (batch deploy, restart x3, remove x3, leave, rejoin) $4 snapshots of every machine's labelled containers against the pod lists (one every ~3 s): $1 distinct containers seen, $2 allocations with two containers, $3 containers listed by no pod list (${5:-} ${6:-})"
	note COR-066 "not checked here: 100 seeds, the record's exact 20-step sequence with a 2 s listing (this run: the steps above, about one snapshot per 3 s), the negative control (a build that starts from a view read before the last stop intent; in process: the oracle is run on a bad input)"
	return 0
}

# events_restart M: the events listener of a machine whose docker engine restarted or that joined again.
events_restart() {
	mx "$1" sh -c 'pkill -f "docker events" ; true' >/dev/null 2>&1 </dev/null
	docker exec -d "$(ctr "$1")" sh -c 'docker events --filter type=container --format "{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}} sig={{.Actor.Attributes.signal}}" >> /root/events.log 2>&1'
}

# ── SIGNALS: COR-213 ────────────────────────────────────────────────────────────────────────

# sig_cmd ID VER MODE(trap|trap2|ignore): the pod of the SIGNALS runs. It serves "ID-<hostname>-<uuid> VER" on 8080 (busybox
# httpd -vv logs "url:/" when a request arrives at the pod, so the pod's own log holds every arrival, with Docker's time
# stamp), answers its health path /healthz, prints "SIGTERM-received" when its trap runs, and then exits at once (trap),
# after 2 s (trap2) or never (ignore: only the SIGKILL of the daemon ends it).
sig_cmd() {
	local on_term
	case $3 in
	trap) on_term='echo SIGTERM-received; exit 0' ;;
	trap2) on_term='echo SIGTERM-received; sleep 2; exit 0' ;;
	*) on_term='echo SIGTERM-received' ;;
	esac
	printf 'mkdir -p /www; echo %s-$(hostname)-$(cut -c1-8 /proc/sys/kernel/random/uuid) %s > /www/index.html; echo ok > /www/healthz; httpd -f -vv -p 8080 -h /www & trap "%s" TERM; while true; do sleep 1 & wait $!; done' "$1" "$2" "$on_term"
}

# probe_env on|off: NCA_PROBE in the daemon's unit on m1 to m3 (the leader then prints STOP_GATE_LEADER lines, the time the
# stop gate of a pod passed and how long after its withdrawal), then a daemon restart.
probe_env() {
	local m
	for m in m1 m2 m3; do
		if [ "$1" = on ]; then
			mx "$m" sh -c 'mkdir -p /etc/systemd/system/nca.service.d && printf "[Service]\nEnvironment=NCA_PROBE=1\n" > /etc/systemd/system/nca.service.d/probe.conf && systemctl daemon-reload && systemctl restart nca' >>"$LOG" 2>&1 </dev/null
		else
			mx "$m" sh -c 'rm -f /etc/systemd/system/nca.service.d/probe.conf && systemctl daemon-reload && systemctl restart nca' >>"$LOG" 2>&1 </dev/null
		fi
	done
	sleep 8
	wait_until 120 "3 machines active after the probe restart" machines_ready 3
	sleep 5
}

step_signals() {
	local img cause n=0 id ok rc t0 want m left t_epoch swpid f
	(umask 077 && printf "Authorization: Bearer %s\n" "$(cat "$KEY_FILE")" >"$WORK/auth.hdr")
	probe_env on
	for img in trap2 ignore; do
		for cause in scale update restart stop remove; do
			n=$((n + 1))
			id="sg$n"
			if [ -n "${SIG_ONLY:-}" ]; then case " $SIG_ONLY " in *" $cause/${img%2} "*) ;; *) continue ;; esac; fi
			events_start
			mkdeploy "$id" 150 --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health /healthz --cmd "$(sig_cmd "$id" 1 "$img")" --route "$id.b2.test" || { fail COR-213 "deploy of $id ($cause/$img) failed"; continue; }
			sleep 3
			: >"$WORK/$id.before"
			for m in m1 m2 m3 m4; do
				ctns_on "$m" | awk -v m="$m" -v a="$id/" 'index($2, a) == 1 { print m, $1, $5 }' | while read -r mm cid nm; do
					echo "$mm $cid $nm $(mx "$mm" docker exec "$cid" cat /www/index.html </dev/null | awk '{print $1}')" >>"$WORK/$id.before"
				done
			done
			# follow the log of every old container inside its machine (the container is gone when the stop is over)
			while read -r mm cid nm _; do
				docker exec -d "$(ctr "$mm")" sh -c "docker logs -t -f $cid > /root/plog-$nm.txt 2>&1"
			done <"$WORK/$id.before"
			stream_start "$id" "$id.b2.test" 0.02 1
			rm -f "$WORK/$id.sw"
			python3 "$HERE/podwatch.py" "https://$(ip_of m1):7400" "$WORK/auth.hdr" "$id" 300 0.25 "$WORK/$id.sw" >/dev/null 2>>"$LOG" &
			swpid=$!
			sleep 4
			t_epoch=$(date +%s)
			t0=$(now_ms)
			want=0
			case $cause in
			scale) python3 "$HERE/mkapp.py" "$id" --image busybox:stable --scale 2 --cpu 0.05 --mem 48 --health /healthz --route "$id.b2.test" --cmd "$(sig_cmd "$id" 1 "$img")" | on_m1 "b2-$id.json" && deploy_file "b2-$id.json" >>"$LOG" 2>&1; want=2 ;;
			update) python3 "$HERE/mkapp.py" "$id" --image busybox:stable --scale 3 --cpu 0.05 --mem 48 --health /healthz --route "$id.b2.test" --cmd "$(sig_cmd "$id" 2 "$img")" | on_m1 "b2-$id.json" && deploy_file "b2-$id.json" >>"$LOG" 2>&1 ;;
			restart) nca_on m1 app restart "$id" >>"$LOG" 2>&1 ;;
			stop) nca_on m1 app stop "$id" >>"$LOG" 2>&1 ;;
			remove) nca_on m1 app remove "$id" >>"$LOG" 2>&1 ;;
			esac
			# wait until none of the old containers is left running except the survivors
			old_left() {
				left=0
				for m in m1 m2 m3 m4; do left=$((left + $(ctns_on "$m" | awk -v a="$id/" 'index($2, a) == 1' | grep -cFf <(awk '{print $3}' "$WORK/$id.before")))); done
				[ "$left" -le "$want" ]
			}
			wait_until 270 "old containers of $id gone" old_left
			sleep 4
			stream_stop "$id"
			kill "$swpid" 2>/dev/null
			wait "$swpid" 2>/dev/null
			term_report "$id" >"$WORK/$id.terms"
			: >"$WORK/$id.journal"
			for m in m1 m2 m3 m4; do
				mx "$m" journalctl -u nca --since "@$((t_epoch - 2))" -o short-unix --no-pager </dev/null 2>/dev/null | grep 'STOP_GATE' | sed "s/^/$m /" >>"$WORK/$id.journal"
			done
			while read -r mm cid nm _; do mx "$mm" cat "/root/plog-$nm.txt" </dev/null >"$WORK/$id.plog.$nm" 2>/dev/null; done <"$WORK/$id.before"
			python3 "$HERE/sig_analyse.py" "$WORK" "$id" "$cause" "${img%2}" "$t0" "$([ "$cause" = scale ] || [ "$cause" = update ] || [ "$cause" = restart ] && echo 1 || echo 0)" >"$WORK/$id.sig" 2>>"$LOG"
			rc=$?
			[ "$rc" = 0 ] && ok=1 || ok=0
			verdict COR-213 "$ok" "$(head -n 1 "$WORK/$id.sig")"
			tail -n +2 "$WORK/$id.sig" | while read -r l; do
				case $l in
				"NOTE "*) note COR-213 "${l#NOTE }" ;;
				*) log "COR-213 $id $l"; printf 'ROW %s %s\n' "$id" "$l" ;;
				esac
			done
			python3 "$HERE/sig_status.py" "$WORK/$id.sw" "$cause" "$t0" >"$WORK/$id.status" 2>>"$LOG"
			[ $? = 0 ] && ok=1 || ok=0
			verdict COR-213 "$ok" "$cause/${img%2}: $(head -n 1 "$WORK/$id.status")"
			# keep this cause's files as artifacts, the request stream above all: a failed request can then be placed on the timeline
			mkdir -p "$WORK/sig-art"
			for f in flow sw sig status terms journal before; do [ -f "$WORK/$id.$f" ] && cp "$WORK/$id.$f" "$WORK/sig-art/$cause-${img%2}.$f"; done
			echo "$t0" >"$WORK/sig-art/$cause-${img%2}.t0"
			[ "$cause" = remove ] || nca_on m1 app remove "$id" >>"$LOG" 2>&1
		done
	done
	probe_env off
	note COR-213 "this run: 5 stop causes x 2 images at 50 requests per second per ingress machine and host; withdrawal time from the STOP_GATE line of the machine that sends the SIGTERM (NCA_PROBE on) less its waited_ms, SIGTERM time from the pod's own log, arrivals from the pod's access log (httpd -vv); for the trap image the container's exit (Docker die event) is measured from the moment the stop command was sent (apps.stop, apps.remove, scale-down) or, for an update and a restart, which replace the pods one at a time, from the last status sample before that pod read draining (decision 88), and must be at most 5 s (DECISIONS 81); the time from the CLI command to each exit is printed as a NOTE; the status words per cause come from the pod list sampled every 0.25 s; not run here: the persistent-volume sigterm file variant (11) and the negative control (a build that kills at 20 s)"
	return 0
}

# ── ROLL: COR-082 ───────────────────────────────────────────────────────────────────────────

declare -A ROLL_IMAGES=()

roll_topology() {
	nca_on m1 machines >"$WORK/roll-machines.json" || return 1
	python3 - "$WORK/roll-machines.json" "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" <<'PY'
import json
import sys

machines = json.load(open(sys.argv[1]))["items"]
active = {m["address"].rsplit(":", 1)[0] for m in machines if m["status"] == "active"}
ingress = {m["address"].rsplit(":", 1)[0] for m in machines if m["ingress"]}
print(f"{len(active)} active machines and {len(ingress)} ingress machines")
sys.exit(not (len(machines) == 3 and active == set(sys.argv[2:]) and ingress == set(sys.argv[2:4])))
PY
}

roll_prepare_images() {
	local repo=127.0.0.1:5510/cor082/web registry=registry:2.8.3 archive="$WORK/roll-images.tar"
	local base=python:3.11-slim-bookworm
	local version m tag digest image_container
	local -a tagged=()
	docker image inspect "$registry" >/dev/null 2>&1 || timeout 300 docker pull "$registry" >>"$LOG" 2>&1 || return 1
	docker image inspect "$base" >/dev/null 2>&1 || timeout 300 docker pull "$base" >>"$LOG" 2>&1 || return 1
	for version in v1 v2 v3 v4; do
		tag="$repo:$version"
		image_container=$(docker create --pull=never "$base" 2>>"$LOG") || return 1
		printf '%s\n' "$version" >"$WORK/nca-roll-version"
		if ! docker cp "$WORK/nca-roll-version" "$image_container:/nca-roll-version" >>"$LOG" 2>&1 ||
			! docker cp "$HERE/roll_web.py" "$image_container:/nca-roll-server.py" >>"$LOG" 2>&1 ||
			! docker commit "$image_container" "$tag" >>"$LOG" 2>&1; then
			docker rm "$image_container" >>"$LOG" 2>&1
			return 1
		fi
		docker rm "$image_container" >>"$LOG" 2>&1 || return 1
		tagged+=("$tag")
	done
	timeout 120 docker save -o "$archive" "$registry" "${tagged[@]}" >>"$LOG" 2>&1 || return 1
	for m in m1 m2 m3; do
		MX_TIMEOUT=120 mx "$m" docker load <"$archive" >>"$LOG" 2>&1 || return 1
		if ! mx "$m" docker inspect cor082-registry >/dev/null 2>&1 </dev/null; then
			mx "$m" docker run -d --name cor082-registry --network host \
				-e REGISTRY_HTTP_ADDR=127.0.0.1:5510 "$registry" >>"$LOG" 2>&1 </dev/null || return 1
		fi
		wait_until 45 "$m rollout registry answers" mx "$m" curl -fsS -m 2 http://127.0.0.1:5510/v2/ || return 1
		for version in v1 v2 v3 v4; do
			tag="$repo:$version"
			mx "$m" docker push "$tag" >>"$LOG" 2>&1 </dev/null || return 1
			digest=$(mx "$m" docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$tag" </dev/null |
				awk -v prefix="$repo@sha256:" 'index($0, prefix) == 1 { print; exit }')
			[ -n "$digest" ] || return 1
			[ "${ROLL_IMAGES[$version]:-$digest}" = "$digest" ] || return 1
			ROLL_IMAGES[$version]=$digest
		done
	done
	rm -f "$archive"
	if [ "$(printf '%s\n' "${ROLL_IMAGES[@]}" | sort -u | wc -l)" -ne 4 ]; then return 1; fi
	for version in v1 v2 v3 v4; do note COR-082 "fixture image $version on m1, m2 and m3: ${ROLL_IMAGES[$version]}"; done
}

# Report the observed start rate independently per ingress. The 0.1 RPS band allows
# millisecond timestamps and the phase of the first and last starts.
roll_rates() {
	python3 - "$WORK/$1.flow" <<'PY'
from collections import defaultdict
import sys

starts = defaultdict(list)
missed = 0
for line in open(sys.argv[1]):
    row = line.split()
    if row[6] == "DispatchCapacity":
        missed += 1
    else:
        starts[row[2]].append((int(row[0]), float(row[8])))
plans = {}
for line in open(sys.argv[1] + ".plan"):
    ip, _, duration, count = line.split()
    plans[ip] = (float(duration), int(count))
ok = len(plans) == 2 and starts.keys() == plans.keys() and not missed
for ip, samples in sorted(starts.items()):
    samples.sort()
    duration, scheduled = plans.get(ip, (0, 0))
    span = samples[-1][0] - samples[0][0]
    rate = (len(samples) - 1) * 1000 / span if span > 0 else 0
    gap = max((b[0] - a[0] for a, b in zip(samples, samples[1:])), default=0)
    lag_sample = sorted(t[1] for t in samples)
    p99 = lag_sample[(len(samples) * 99 + 99) // 100 - 1]
    late = sum(t > 20 for t in lag_sample)
    print(f" {ip} {rate:.2f} requests/s ({len(samples)}/{scheduled} starts in {duration:.3f} s, "
          f"max gap {gap} ms, dispatch lag p99 {p99:.1f} ms/max {lag_sample[-1]:.1f} ms, {late} over 20 ms);", end="")
    ok = ok and scheduled == len(samples) and abs(scheduled - duration * 50) <= 1.01
    ok = ok and 49.9 <= rate <= 50.1 and p99 <= 20 and lag_sample[-1] <= 100
print(f" {missed} scheduled dispatches without a client")
sys.exit(not ok)
PY
}

roll_analyse() { # NAME OLDVER NEWVER T_DEPLOY_DONE_MS OLDGEN NEWGEN
	python3 - "$WORK/$1" "$2" "$3" "$4" "$5" "$6" <<'PY'
import json
import re
import sys
prefix = sys.argv[1]
rows = [l.split() for l in open(f"{prefix}.flow")]
old, new, t_done = sys.argv[2], sys.argv[3], int(sys.argv[4])
old_gen, new_gen = map(int, sys.argv[5:7])
failed = [r for r in rows if r[4] != "200"]
body = re.compile(r"r82-main-(\d+)-[0-9a-f]{8}_(v\d+)_(\d{13})")
answers = [(row, body.fullmatch(row[7])) for row in rows if row[4] == "200"]
vers = {}
seen_by_ingress = {}
for row, match in answers:
    if match:
        version = match[2]
        vers[version] = vers.get(version, 0) + 1
        seen_by_ingress.setdefault(row[2], set()).add(version)
malformed = sum(1 for _, match in answers if not match)
end = max(int(r[1]) for r in rows)
last = [match for row, match in answers if int(row[0]) >= end - 25000]
tail_new = sum(1 for match in last if match and match[2] == new)
slow = sum(1 for r in rows if r[4] == "200" and float(r[5]) > 1)
late_old = sum(1 for row, match in answers if int(row[1]) >= t_done + 5000 and match and match[2] == old)

ready = {}
for event in json.load(open(f"{prefix}.ready.json"))["items"]:
    data = event["data"]
    if data["app_id"] == "r82" and data["generation"] == new_gen:
        ready[int(data["pod_id"].split(":")[1])] = event["timestamp"]
sigterm = {}
term_exit = {}
for line in open(f"{prefix}.terms"):
    _, name, term, kill, die = line.split()
    match = re.fullmatch(r"nca-r82-main-(\d+)-g(\d+)", name)
    if match and int(match[2]) == old_gen and term != "-":
        slot = int(match[1])
        sigterm[slot] = int(term) // 1_000_000
        if kill == "-" and die != "-" and int(die) >= int(term):
            term_exit[slot] = (int(die) - int(term)) // 1_000_000

first_new = {}
after_sigterm = 0
for _, match in answers:
    if not match:
        continue
    slot, version, arrived = int(match[1]), match[2], int(match[3])
    if version == new:
        first_new[slot] = min(first_new.get(slot, arrived), arrived)
    elif version == old and slot in sigterm and arrived >= sigterm[slot]:
        after_sigterm += 1
holds = {slot: start - ready[slot] for slot, start in first_new.items() if slot in ready}
slots = {0, 1, 2}
timing_ok = holds.keys() == slots and term_exit.keys() == slots and min(holds.values()) >= 10000 and not after_sigterm
generation_ok = old_gen < new_gen and len(seen_by_ingress) == 2 and all(v == {old, new} for v in seen_by_ingress.values())
tails = {ip: max(int(r[0]) for r in rows if r[2] == ip) - t_done for ip in seen_by_ingress}
# The last scheduled start can be up to one 20 ms period before the 30 s cutoff.
tail_ok = len(tails) == 2 and min(tails.values()) >= 29975
print(f"{len(rows)} requests, {len(failed)} failed, {malformed} invalid response identities, {slow} slower than 1 s, answers by version {vers}, last 25 s: {tail_new} of {len(last)} from {new}, {late_old} old answers after completion + 5 s; "
      f"first new request minus readiness in ms by slot: {holds}, {after_sigterm} old backend arrivals at or after SIGTERM, "
      f"old process exit after SIGTERM without SIGKILL in ms by slot: {term_exit}, last request starts after completion in ms by ingress: {tails}")
sys.exit(0 if not failed and not malformed and generation_ok and tail_ok and last and tail_new == len(last) and len(rows) >= 6000 and not late_old and timing_ok else 1)
PY
}

# roll_warm APP HOST [PATH]: before a stream starts (decision 88), wait until the route answers 200 through every ingress machine the
# stream uses: 20 consecutive 200 answers from each, within 30 s (else a FAIL line and status 1). A NOTE says how long it took
# and how many non-200 answers (by code, 000 = no answer) were seen meanwhile: the proxies load a fresh app's upstreams a moment
# after it reads ready, and that number is evidence for that product observation, not part of what COR-082 measures.
roll_warm() {
	local app=$1 host=$2 path=${3:-/} t0 ip code all=0 total=0 bad=0 per="" cs="" c
	declare -A streak=() nb=() codes=()
	for ip in $INGRESS_IPS; do
		streak[$ip]=0
		nb[$ip]=0
	done
	t0=$(now_ms)
	while [ $(($(now_ms) - t0)) -lt 30000 ]; do
		all=1
		for ip in $INGRESS_IPS; do
			code=$(curl -s -m 2 -o /dev/null -w '%{http_code}' -H "Host: $host" "http://$ip$path" 2>/dev/null) || code=000
			total=$((total + 1))
			if [ "$code" = 200 ]; then
				streak[$ip]=$((streak[$ip] + 1))
			else
				streak[$ip]=0
				nb[$ip]=$((nb[$ip] + 1))
				bad=$((bad + 1))
				codes[${code:-000}]=$((${codes[${code:-000}]:-0} + 1))
			fi
			[ "${streak[$ip]}" -ge 20 ] || all=0
		done
		[ "$all" = 1 ] && break
		sleep 0.05
	done
	for ip in $INGRESS_IPS; do per="$per $ip:${nb[$ip]}"; done
	for c in "${!codes[@]}"; do cs="$cs $c x${codes[$c]}"; done
	if [ "$all" != 1 ]; then
		fail COR-082 "warm-up of $app ($host$path) did not finish: 20 consecutive 200 answers from every ingress machine were not reached within 30 s ($total requests, $bad non-200:${cs:- none}; non-200 per ingress machine:$per)"
		return 1
	fi
	note COR-082 "warm-up of $app ($host$path) before its stream: 20 consecutive 200 answers from each of the $(echo $INGRESS_IPS | wc -w) ingress machines after $(($(now_ms) - t0)) ms, $total requests, $bad non-200 answers meanwhile (${cs:- none}; per ingress machine:$per)"
}

roll_diagnostics() { # RUN START_EPOCH
	local run=$1 since=$2 m
	for m in m1 m2 m3; do
		mx "$m" journalctl -u nca --no-pager -o short-iso-precise --since "@$since" </dev/null 2>&1 |
			grep -viE 'token|api.?key|secret' >"$WORK/$run-$m-daemon.log"
		mx "$m" awk '$3 ~ /^nca-r82(k)?-/' /root/events.log </dev/null >"$WORK/$run-$m-events.log" 2>&1
		mx "$m" ip -4 route show dev nca-wg </dev/null >"$WORK/$run-$m-overlay-routes.txt" 2>&1
		if [ "$m" != m3 ]; then
			mx "$m" docker logs --since "$since" nca-caddy </dev/null >"$WORK/$run-$m-caddy.log" 2>&1
			mx "$m" docker logs --since "$since" nca-caddy-dns </dev/null >"$WORK/$run-$m-caddy-dns.log" 2>&1
		fi
	done
}

roll_deploy() { # APP VERSION [WAIT]
	local app=$1 version=$2
	mkdeploy "$app" "${3:-}" --image "${ROLL_IMAGES[$version]}" --scale 3 --cpu 0.2 --mem 128 \
		--health /health --route "$app.b2.test" --env "ROLL_APP=$app" --cmd 'exec python3 /nca-roll-server.py'
}

roll_preflight() { # validate a steady 50 requests/s per ingress before deploying
	local app=$1 name="$1-preflight" rates failures
	FLOW_OPEN_LOOP=1 FLOW_PATH=/ FLOW_TIMEOUT=2 stream_start "$name" "$app.b2.test" 0.02
	sleep 10
	stream_stop "$name"
	failures=$(stream_failed "$name")
	local ok=1
	rates=$(roll_rates "$name") || ok=0
	printf '%s\n' "$app preflight: $(stream_total "$name") requests, $failures failed.$rates"
	[ "$failures" = 0 ] && [ "$ok" = 1 ]
}

# The old and new Docker containers can share a slot. Retain the generation as well as the slot.
roll_containers() {
	local m
	for m in m1 m2 m3; do
		ctns_on "$m" | awk -v m="$m" '$2 ~ /^r82k\// { print m, $0 }'
	done
}

roll_control() (
	local old_rows old_generation new_row slot new_m new_name killed_m killed_cid killed_name
	local deploy_pid deadline started killed preflight
	roll_deploy r82k v1 150 || return 1
	roll_warm r82k r82k.b2.test >/dev/null || return 1
	if ! preflight=$(roll_preflight r82k); then echo "$preflight"; return 1; fi
	old_rows=$(roll_containers)
	if [ "$(wc -l <<< "$old_rows")" != 3 ]; then echo "expected three original pods"; return 1; fi
	read -r _ _ _ _ old_generation _ <<< "$old_rows"
	FLOW_OPEN_LOOP=1 FLOW_PATH=/ FLOW_TIMEOUT=2 stream_start r82k r82k.b2.test 0.02
	trap 'stream_stop r82k' EXIT
	sleep 4

	roll_deploy r82k v2 &
	deploy_pid=$!
	deadline=$((SECONDS + 30))
	while true; do
		new_row=$(roll_containers | awk -v old="$old_generation" '$5 != old { print; exit }')
		[ -z "$new_row" ] || break
		if [ "$SECONDS" -ge "$deadline" ]; then echo "replacement did not start"; return 1; fi
		sleep 0.05
	done
	read -r new_m _ slot _ _ new_name <<< "$new_row"
	read -r killed_m killed_cid _ _ _ killed_name < <(awk -v slot="$slot" '$3 == slot' <<< "$old_rows") || return 1
	mx "$killed_m" docker kill --signal KILL "$killed_cid" </dev/null >>"$LOG" 2>&1 || return 1
	wait "$deploy_pid" || return 1
	sleep 3
	stream_stop r82k
	trap - EXIT

	started=$(ev_times "$new_m" "$new_name" start | head -n 1)
	killed=$(ev_times "$killed_m" "$killed_name" kill 9 | head -n 1)
	if [ -z "$started" ] || [ -z "$killed" ] || [ "$killed" -lt "$started" ]; then
		echo "cannot establish replacement start and old SIGKILL order"; return 1
	fi
	printf '%s ' "$preflight. scale=3; $killed_m/$killed_name SIGKILL $(((killed - started) / 1000000)) ms after its replacement $new_m/$new_name started (start_ns=$started kill_ns=$killed);"
	local ok=1
	awk -v kill_ms="$((killed / 1000000))" '
		$5 != 200 && $2 < kill_ms { before++ }
		$5 != 200 && $1 <= kill_ms && $2 >= kill_ms { interrupted++ }
		$5 != 200 { failed++ }
		END {
			printf "%d requests with a 2 s timeout, %d failed (%d before SIGKILL, %d in flight at SIGKILL)\n", NR, failed, before, interrupted
			exit !(before == 0 && interrupted >= 1)
		}
	' "$WORK/r82k.flow" || ok=0
	roll_rates r82k || ok=0
	[ "$ok" = 1 ]
)

step_roll() {
	local run ok t0 t_done since out rates old new old_gen new_gen
	if out=$(roll_topology); then note COR-082 "$out"; else fail COR-082 "expected three active machines, exactly m1 and m2 ingress ($out)"; return 1; fi
	roll_prepare_images || { fail COR-082 "could not prepare four pinned fixture images"; return 1; }
	roll_deploy r82 v1 150 || { fail COR-082 "deploy of r82 failed"; return 1; }
	roll_warm r82 r82.b2.test || return 1
	since=$(date +%s)
	if out=$(roll_preflight r82); then
		note COR-082 "$out"
	else
		roll_diagnostics r82-preflight "$since"
		fail COR-082 "$out"
		return 1
	fi
	old=v1
	old_gen=$(gen_of r82)
	for run in 1 2 3; do
		new="v$((run + 1))"
		roll_warm r82 r82.b2.test || return 1
		since=$(date +%s)
		FLOW_OPEN_LOOP=1 FLOW_PATH=/ FLOW_TIMEOUT=2 stream_start "roll$run" r82.b2.test 0.02
		sleep 5
		t0=$(now_ms)
		if ! roll_deploy r82 "$new" 150; then
			stream_stop "roll$run"
			roll_diagnostics "roll$run" "$since"
			fail COR-082 "run $run deploy did not finish"
			return 1
		fi
		t_done=$(now_ms)
		sleep 30
		stream_stop "roll$run"
		new_gen=$(gen_of r82)
		nca_on m1 events --types pod.ready --limit 1000 >"$WORK/roll$run.ready.json"
		term_report r82 >"$WORK/roll$run.terms"
		if out=$(roll_analyse "roll$run" "$old" "$new" "$t_done" "$old_gen" "$new_gen" 2>>"$LOG"); then
			ok=1
		else
			ok=0
		fi
		rates=$(roll_rates "roll$run") || ok=0
		if [ "$ok" != 1 ]; then roll_diagnostics "roll$run" "$since"; fi
		verdict COR-082 "$ok" "run $run ($old -> $new, 50 requests per second per ingress machine and host, new connection each, 2 s time-out, ingress m1 and m2): $out; rollout and tail took $(($(now_ms) - t0)) ms;$rates"
		old=$new
		old_gen=$new_gen
	done
	since=$(date +%s)
	if out=$(roll_control); then
		ok=1
	else
		ok=0
		roll_diagnostics r82k "$since"
	fi
	verdict COR-082 "$ok" "negative control: $out"
	nca_on m1 app remove r82k >>"$LOG" 2>&1
	nca_on m1 app remove r82 >>"$LOG" 2>&1
	return 0
}

# ── LOGS: COR-062 ───────────────────────────────────────────────────────────────────────────

# log_pod_cmd: a pod that writes one numbered line every 100 ms ("<epoch_ns> <index> out|err", even indexes on stdout, odd on
# stderr), a 16 KiB line after the sixth, and exits on SIGTERM. busybox date has no %N, so the clock is /proc/uptime
# (hundredths) aligned to a second boundary at the start.
log_pod_cmd() {
	local script b64
	script='s=$(date +%s); while [ "$(date +%s)" = "$s" ]; do :; done
read u0 _ </proc/uptime
e0=$((s + 1))
trap "exit 0" TERM
mkdir -p /www; echo ok > /www/index.html; httpd -p 8080 -h /www
i=0
while true; do
	read u _ </proc/uptime
	t=$(awk "BEGIN { printf \"%.0f\", ($e0 + $u - $u0) * 1000000000 }")
	if [ $((i % 2)) = 0 ]; then echo "$t $i out"; else echo "$t $i err" >&2; fi
	if [ $i = 5 ]; then printf "BIG-%s\n" "$(head -c 16384 /dev/zero | tr "\0" x)"; fi
	i=$((i + 1))
	read u2 _ </proc/uptime
	sleep $(awk "BEGIN { d = $u0 + $i * 0.1 - $u2; if (d < 0) d = 0; printf \"%.3f\", d }")
done'
	b64=$(printf '%s\n' "$script" | base64 -w0)
	printf 'echo %s | base64 -d > /tmp/l.sh; exec sh /tmp/l.sh' "$b64"
}

# logs_verdict FILE LABEL [T_SCALE0_MS]: the checks of COR-062 on one log_follow.py result.
logs_verdict() {
	python3 - "$1" "$2" "${3:-}" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
bad = []
follow = bool(sys.argv[3])
if d["lines"] < (540 if follow else 500): bad.append(f"only {d['lines']} numbered lines")
if follow and not 599 <= d["window"] <= 601: bad.append(f"{d['window']} lines written in the 60 s of the follow (want 600)")
if d["gaps"]: bad.append(f"gaps {d['gaps']}")
if d["out_of_order"]: bad.append(f"{d['out_of_order']} out of order")
if d["duplicates"]: bad.append(f"{d['duplicates']} duplicates")
if d["stdout"] < 200 or d["stderr"] < 200: bad.append(f"stdout {d['stdout']} stderr {d['stderr']}")
if d["big_whole"] is not True: bad.append(f"16 KiB line whole: {d['big_whole']}")
tail = ""
if follow:
    if d["max_latency_s"] is None or d["max_latency_s"] > 5: bad.append(f"slowest line {d['max_latency_s']} s (limit 5)")
    ended = (d["ended_ms"] - int(sys.argv[3])) / 1000
    tail = f", {d['window']} lines written within the 60 s follow window (want 600), slowest line {d['max_latency_s']} s after its write, stream ended {ended:.1f} s after the scale-0 deploy (limit 45) with exit code {d['rc']}"
    if ended > 45 or d["rc"] != 0: bad.append("the stream did not end cleanly within 45 s")
print(f"{sys.argv[2]}: {d['lines']} numbered lines (stdout {d['stdout']}, stderr {d['stderr']}), {len(d['gaps'])} gaps, {d['out_of_order']} out of order, {d['duplicates']} duplicates, 16 KiB line whole {d['big_whole']}{tail}" + ("; " + "; ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
PY
}

step_logs() {
	local host m obs ok out t_scale0 pid
	app_json l62 1 "$(log_pod_cmd)" || { fail COR-062 "deploy of l62 failed"; return 1; }
	for m in m1 m2 m3; do [ "$(ctns_on "$m" | grep -c ' l62/')" -ge 1 ] && host=$m; done
	obs=m1
	[ "$host" != m1 ] || obs=m2
	sleep 3
	LOG_FOLLOW_RAW="$WORK/l62.follow.raw" python3 "$HERE/log_follow.py" follow "$(ctr "$obs")" l62 60 >"$WORK/l62.follow" 2>>"$LOG" &
	pid=$!
	sleep 62
	for m in m1 m2; do
		python3 "$HERE/log_follow.py" read "$(ctr "$m")" l62 >"$WORK/l62.read-$m" 2>>"$LOG"
		out=$(logs_verdict "$WORK/l62.read-$m" "read through $m (the pod is on $host$([ "$m" = "$host" ] && echo ", the reading machine itself"))") && ok=1 || ok=0
		verdict COR-062 "$ok" "$out"
	done
	t_scale0=$(now_ms)
	python3 "$HERE/mkapp.py" l62 --image busybox:stable --scale 0 --cpu 0.05 --mem 48 --health / --cmd "$(log_pod_cmd)" | on_m1 b2-l62.json && deploy_file b2-l62.json >>"$LOG" 2>&1
	wait "$pid"
	out=$(logs_verdict "$WORK/l62.follow" "follow through $obs for 60 s (the pod is on $host)" "$t_scale0") && ok=1 || ok=0
	verdict COR-062 "$ok" "$out"
	nca_on m1 app remove l62 >>"$LOG" 2>&1
	note COR-062 "the follow window of 60 s holds the 600 numbered lines of a pod that writes on an absolute 100 ms schedule (599 to 601 allowed for the window edges); the reads cover the 62 s; not run: the negative control (a build that reads only local containers)"
	return 0
}

# ── ROUTES: COR-079 ─────────────────────────────────────────────────────────────────────────

nginx_cmd() { # ID
	printf 'printf "server { listen 80; location / { return 200 \\"%s \\$uri\\\\n\\"; } }" > /etc/nginx/conf.d/default.conf; exec nginx -g "daemon off;"' "$1"
}

step_routes() {
	local ok app path m ip rows bad=0 total=0 req want got
	# the record's own scenario: app web (shop.test) and app api (shop.test/api), 20 requests for each of 5 paths per ingress machine
	for spec in "web:/" "api:/api"; do
		app=${spec%%:*}
		path=${spec#*:}
		mkdeploy_pathed "$app" "$path" 150 --image nginx:stable-alpine --port 80 --cpu 0.05 --mem 48 --health / --route shop.test --cmd "$(nginx_cmd "$app")" ||
			{ fail COR-079 "deploy of $app (route shop.test$path) failed"; return 1; }
	done
	wait_shop() { [ "$(curl -s -m 3 -H 'Host: shop.test' "http://$(ip_of m1)/api/v1/items")" = "api /api/v1/items" ]; }
	wait_until 60 "shop routes loaded" wait_shop
	local rtotal=0 rbad=0 rcount
	for ip in $INGRESS_IPS; do
		for r in /:web /about:web /api:api /api/v1/items:api /apix:web; do
			req=${r%%:*}
			want="${r#*:} $req"
			for round in $(seq 1 20); do
				got=$(curl -s -m 3 -H 'Host: shop.test' "http://$ip$req")
				rtotal=$((rtotal + 1))
				[ "$got" = "$want" ] || { rbad=$((rbad + 1)); [ "$rbad" -le 3 ] && log "shop mismatch via $ip $req: got '$got', want '$want'"; }
			done
		done
	done
	rcount=$((rtotal - rbad))
	[ "$rtotal" = 200 ] && [ "$rbad" = 0 ] && ok=1 || ok=0
	verdict COR-079 "$ok" "the record's apps web (shop.test) and api (shop.test, path /api): $rcount of $rtotal requests (20 each for /, /about, /api, /api/v1/items and /apix on each of the $(echo $INGRESS_IPS | wc -w) ingress machines) reached the expected app with the path unchanged (/apix goes to web)"
	got=$(curl -s -m 3 -o /dev/null -w '%{http_code}' -H 'Host: shop.test' "http://$(ip_of m3)/api" 2>/dev/null)
	[ "$got" != 200 ] && ok=1 || ok=0
	verdict COR-079 "$ok" "port 80 of the third machine (no ingress) answers nothing for shop.test/api (got HTTP $got, curl exit $(curl -s -m 3 -o /dev/null -H 'Host: shop.test' "http://$(ip_of m3)/api" >/dev/null 2>&1; echo $?))"
	for app in web api; do nca_on m1 app remove "$app" >>"$LOG" 2>&1; done
	# five apps on one domain, five route paths
	for spec in "r79root:/" "r79api:/api" "r79v2:/api/v2" "r79st:/static" "r79img:/static/img"; do
		app=${spec%%:*}
		path=${spec#*:}
		mkdeploy_pathed "$app" "$path" 150 --image nginx:stable-alpine --port 80 --cpu 0.05 --mem 48 --health / --route r79.b2.test --cmd "$(nginx_cmd "$app")" ||
			{ fail COR-079 "deploy of $app (route $path) failed"; return 1; }
	done
	wait_routes() { # every one of the five routes answers on both ingress machines
		local ipx pr
		for ipx in $INGRESS_IPS; do
			for pr in /:r79root /api:r79api /api/v2:r79v2 /static:r79st /static/img:r79img; do
				[ "$(curl -s -m 3 -H 'Host: r79.b2.test' "http://$ipx${pr%%:*}/x")" = "${pr#*:} ${pr%%:*}/x" ] || [ "$(curl -s -m 3 -H 'Host: r79.b2.test' "http://$ipx${pr%%:*}")" = "${pr#*:} ${pr%%:*}" ] || return 1
			done
		done
	}
	local t_rt0
	t_rt0=$(now_ms)
	wait_until 60 "routes loaded" wait_routes
	log "COR-079: the five routes answered on both ingress machines $(($(now_ms) - t_rt0)) ms after the last deploy returned ready"
	# request path -> the app that must answer
	local reqs="/:r79root /x:r79root /apiary:r79root /api:r79api /api/users:r79api /api/v20:r79api /api/v2:r79v2 /api/v2/items:r79v2 /static:r79st /static/css/a.css:r79st /static/img:r79img /static/img/a.png:r79img"
	for ip in $INGRESS_IPS; do
		bad=0
		total=0
		for round in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18; do
			for r in $reqs; do
				req=${r%%:*}
				want="${r#*:} $req"
				got=$(curl -s -m 3 -H 'Host: r79.b2.test' "http://$ip$req")
				total=$((total + 1))
				[ "$got" = "$want" ] || { bad=$((bad + 1)); [ "$bad" -le 3 ] && log "route mismatch via $ip $req: got '$got', want '$want'"; }
			done
		done
		[ "$bad" = 0 ] && ok=1 || ok=0
		verdict COR-079 "$ok" "port 80 of the ingress machine $ip: $total requests over 12 paths on 5 routes: $bad answered by the wrong app or with a changed path (longest matching path wins, '/' takes the rest, the path reaches the pod unchanged)"
	done
	# a non-ingress machine serves no route; a request with another Host is not routed
	for m in m3; do
		ip=$(ip_of "$m")
		bad=0
		for i in $(seq 1 20); do
			got=$(curl -s -m 3 -o /dev/null -w '%{http_code}' -H 'Host: r79.b2.test' "http://$ip/api" 2>/dev/null)
			[ "$got" = 200 ] && bad=$((bad + 1))
		done
		[ "$bad" = 0 ] && ok=1 || ok=0
		verdict COR-079 "$ok" "the machine $m without ingress: 20 requests to its port 80 got $bad answers of 200 (curl: $(curl -s -m 3 -o /dev/null -w '%{http_code} exit' -H 'Host: r79.b2.test' "http://$ip/api" 2>&1; echo $?))"
	done
	got=$(curl -s -m 3 -o /dev/null -w '%{http_code}' -H 'Host: other.b2.test' "http://$(ip_of m1)/api")
	[ "$got" != 200 ] && ok=1 || ok=0
	verdict COR-079 "$ok" "control: a request for a host no route names is not answered with 200 (got $got)"
	for app in r79root r79api r79v2 r79st r79img; do nca_on m1 app remove "$app" >>"$LOG" 2>&1; done
	note COR-079 "not checked here: the negative control (a build that configures only the init machine; the non-ingress machine's refusal is the control for 'only on ingress machines'); the longer five-route variant below sends 216 requests over 12 paths per ingress machine as an extra"
	return 0
}

# wait_ms MAX_MS CMD...: poll CMD every 0.25 s; prints the elapsed ms and returns 0 when it succeeded in time.
wait_ms() {
	local max=$1 t0 e
	shift
	t0=$(now_ms)
	while true; do
		if "$@" >/dev/null 2>&1; then echo $(($(now_ms) - t0)); return 0; fi
		e=$(($(now_ms) - t0))
		if [ "$e" -ge "$max" ]; then echo "$e"; return 1; fi
		sleep 0.25
	done
}

# ── NETWORK: RES-007 ────────────────────────────────────────────────────────────────────────

# net_mentions IP...: the number of lines of nft ruleset, routes, neighbours, rules and fdb of every machine that name one of the addresses.
net_mentions() {
	local m n=0 ip pat
	pat=$(printf '%s|' "$@")
	pat=${pat%|}
	for m in "${MACHINES[@]}"; do
		machine_running "$m" || continue
		n=$((n + $(mx "$m" sh -c 'nft list ruleset 2>/dev/null; ip -o route; ip -o neigh; ip rule; bridge fdb show 2>/dev/null' </dev/null | grep -cE "$pat")))
	done
	echo "$n"
}

step_network() {
	local ok ips pat t0 n pod ctn waited
	app_json r7db 3 "$(web_cmd r7db 1 trap)" --route r7db.b2.test || { fail RES-007 "deploy of r7db failed"; return 1; }
	app_json r7web 1 "$(web_cmd r7web 1 trap)" || { fail RES-007 "deploy of r7web failed"; return 1; }
	printf '%s\n' '{"source": "r7web", "target": "r7db", "protocol": "tcp", "bidirectional": false, "name": null}' | on_m1 b2-r7conn.json
	nca_on m1 connection deploy -f /tmp/b2-r7conn.json >>"$LOG" 2>&1 || { fail RES-007 "connection deploy failed"; return 1; }
	ips=$(nca_q app pods r7db | python3 -c 'import json,sys; print(" ".join(a for p in json.load(sys.stdin)["items"] for a in p["addresses"]))')
	[ "$(printf '%s' "$ips" | wc -w)" = 3 ] || { fail RES-007 "r7db has the addresses '$ips', not 3"; return 1; }
	# the web pod's container resolves r7db.internal
	for m in m1 m2 m3; do pod=$(ctns_on "$m" | awk '$2 ~ /^r7web\// {print $1}'); [ -n "$pod" ] && ctn="$m $pod"; done
	resolve() { mx "${ctn% *}" docker exec "${ctn#* }" nslookup r7db.internal </dev/null 2>/dev/null | awk '/^Address/ && $NF ~ /^100[.]/ {print $NF}' | sort | tr '\n' ' '; }
	wait_resolved() { [ "$(resolve | wc -w)" -ge 3 ]; }
	wait_until 60 "r7db.internal resolves to 3 addresses" wait_resolved
	n=$(resolve)
	pat=$(printf '%s ' $ips | sed 's/\./\\./g; s/ $//; s/ /|/g')
	local before_ing before_net
	before_ing=$(curl -s -m 3 -o /dev/null -w '%{http_code}' -H 'Host: r7db.b2.test' "http://$(ip_of m1)/")
	before_net=$(net_mentions $(printf '%s' "$ips" | sed 's/\./\\./g'))
	[ "$before_ing" = 200 ] && [ "$(printf '%s' "$n" | wc -w)" -ge 3 ] && [ "$before_net" -ge 1 ] && ok=1 || ok=0
	verdict RES-007 "$ok" "precondition: r7db.internal answers '$n' inside r7web's pod, the route answers $before_ing, $before_net lines of nft, routes, neighbours and rules name its addresses ($ips)"
	# remove the connection, then the app
	nca_on m1 connection remove 'r7web->r7db/tcp' >>"$LOG" 2>&1 || fail RES-007 "connection remove failed"
	t0=$(now_ms)
	nca_on m1 app remove r7db >>"$LOG" 2>&1 || fail RES-007 "app remove failed"
	wait_dns_gone() { [ "$(resolve | wc -w)" = 0 ]; }
	out=$(wait_ms 5000 wait_dns_gone) && ok=1 || ok=0
	verdict RES-007 "$ok" "r7db.internal answers no pod address inside r7web's pod ${out} ms after the removal command started (limit 5000 ms; answers now: '$(resolve)')"
	wait_route_gone() { [ "$(curl -s -m 2 -o /dev/null -w '%{http_code}' -H 'Host: r7db.b2.test' "http://$(ip_of m1)/")" != 200 ] && [ "$(curl -s -m 2 -o /dev/null -w '%{http_code}' -H 'Host: r7db.b2.test' "http://$(ip_of m2)/")" != 200 ]; }
	out=$(wait_ms $((5000 - ($(now_ms) - t0) + 1000)) wait_route_gone) && ok=1 || ok=0
	verdict RES-007 "$ok" "the route answers nothing 200 on both ingress machines $(($(now_ms) - t0)) ms after the removal command started (limit 5000 ms)"
	wait_rules_gone() { [ "$(net_mentions $(printf '%s' "$ips" | sed 's/\./\\./g'))" = 0 ]; }
	wait_until 90 "no line names the addresses" wait_rules_gone && ok=1 || ok=0
	verdict RES-007 "$ok" "no nft rule, route, neighbour, ip rule or fdb entry of any machine names the removed pods' addresses $(($(now_ms) - t0)) ms after the removal (limit 90000 ms; $(net_mentions $(printf '%s' "$ips" | sed 's/\./\\./g')) lines left)"
	nca_on m1 app remove r7web >>"$LOG" 2>&1
	note RES-007 "the 5 s bounds are measured with the CLI and docker exec in the loop (each probe costs 0.3 s); the record's connection removal and app removal are one after the other here"
	return 0
}

# ── PROBES: COR-212 ─────────────────────────────────────────────────────────────────────────

probe_cmd() { # the pod: a CGI /cgi-bin/h that logs "<seconds> <query> <code>" and answers per /tmp/ready and /tmp/live
	local script b64
	script='#!/bin/sh
q="$QUERY_STRING"
case "$q" in *probe=live*) f=/tmp/live;; *) f=/tmp/ready;; esac
c=$(cat $f 2>/dev/null); [ -n "$c" ] || c=200
age=$(( $(date +%s) - $(cat /tmp/born) ))
case "$q" in *probe=ready*) if [ $age -lt 20 ]; then c=503; fi;; esac
if [ "$c" = slow ]; then sleep 3; c=200; fi
echo "$(date +%s) $q $c" >> /tmp/probe.log
printf "Status: %s X\r\nLocation: /x\r\nContent-Type: text/plain\r\n\r\nok\r\n" "$c"'
	b64=$(printf '%s\n' "$script" | base64 -w0)
	printf 'date +%%s > /tmp/born; mkdir -p /www/cgi-bin; echo %s | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' "$b64"
}

pod_ready() { nca_q app pods "$1" | python3 -c 'import json,sys; p=json.load(sys.stdin)["items"]; print("1" if p and p[0]["ready"] else "0", p[0]["status"] if p else "-")'; }

step_probes() {
	local ok cid m t0 st out code n0 n1 first_ok born ctn before_id i elapsed hold
	app_json pr 1 "$(probe_cmd)" --route pr.b2.test 2>/dev/null
	# the health path must be the CGI: redeploy with it (app_json uses health "/")
	python3 "$HERE/mkapp.py" pr --image busybox:stable --scale 1 --cpu 0.05 --mem 48 --health /cgi-bin/h --route pr.b2.test --cmd "$(probe_cmd)" | on_m1 b2-pr.json
	nca_on m1 app remove pr >>"$LOG" 2>&1
	sleep 3
	t0=$(now_ms)
	deploy_file b2-pr.json >>"$LOG" 2>&1 || { fail COR-212 "deploy of pr failed"; return 1; }
	# readiness gating: sample every second until ready
	local first_ready_ms=""
	for i in $(seq 1 90); do
		st=$(pod_ready pr)
		if [ "${st%% *}" = 1 ]; then first_ready_ms=$(now_ms); break; fi
		sleep 1
	done
	for m in m1 m2 m3; do ctn=$(ctns_on "$m" | awk '$2 ~ /^pr\// {print $1}'); [ -n "$ctn" ] && { cid=$ctn; mm=$m; break; }; done
	[ -n "$first_ready_ms" ] || { fail COR-212 "pr never became ready ($(pod_ready pr))"; return 1; }
	born=$(mx "$mm" docker exec "$cid" cat /tmp/born </dev/null)
	elapsed=$(( first_ready_ms / 1000 - born ))
	[ "$elapsed" -ge 19 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "readiness gating: the pod answers 503 to its ready probe for its first 20 s; it was reported ready ${elapsed} s after its start (want at least 19, so not before its first passing probe)"
	sleep 45
	out=$(mx "$mm" docker exec "$cid" cat /tmp/probe.log </dev/null)
	python3 - "$out" "$born" >"$WORK/probe-analyse.out" 2>&1 <<'PY' && ok=1 || ok=0
import sys
rows = [l.split() for l in sys.argv[1].splitlines() if l.strip()]
born = int(sys.argv[2])
q = {r[1] for r in rows}
rd = [int(r[0]) for r in rows if "probe=ready" in r[1]]
lv = [int(r[0]) for r in rows if "probe=live" in r[1]]
def steady(x):
    x = [t for t in x if t >= born + 30]
    return [b - a for a, b in zip(x, x[1:])]
gr, gl = steady(rd), steady(lv)
bad = []
if q != {"probe=ready", "probe=live"}: bad.append(f"targets seen {sorted(q)}")
if not gr or not gl: bad.append("too few steady-state probes")
if gr and not all(4 <= g <= 6 for g in gr): bad.append(f"ready probe gaps {sorted(set(gr))} s (want 5)")
if gl and not all(8 <= g <= 12 for g in gl): bad.append(f"live probe gaps {sorted(set(gl))} s (want 10)")
print(f"request targets {sorted(q)}; {len(rd)} ready and {len(lv)} live probes in {max(rd + lv) - min(rd + lv)} s; steady-state gaps between ready probes {sorted(set(gr))} s (want 5, whole-second clock: 4 to 6), between live probes {sorted(set(gl))} s (want 10 +- 2)" + ("; " + "; ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
PY
	verdict COR-212 "$ok" "the pod's own CGI log (clock in whole seconds): $(cat "$WORK/probe-analyse.out")"
	# held at 503 for 9 s (at most two failed ready probes at the 5 s cadence): stays ready
	mx "$mm" docker exec "$cid" sh -c "echo 503 > /tmp/ready" </dev/null
	local lost=0 j t_hold
	t_hold=$(now_ms)
	while [ $(($(now_ms) - t_hold)) -lt 9000 ]; do
		[ "$(pod_ready pr | cut -c1)" = 1 ] || lost=1
		sleep 0.2
	done
	mx "$mm" docker exec "$cid" sh -c "echo 200 > /tmp/ready" </dev/null
	t_hold=$(now_ms)
	while [ $(($(now_ms) - t_hold)) -lt 15000 ]; do
		[ "$(pod_ready pr | cut -c1)" = 1 ] || lost=1
		sleep 0.2
	done
	[ "$lost" = 0 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "ready held at 503 for 9 s (at most 2 failed ready probes at the 5 s cadence) polled every 0.2 s: the pod $([ "$lost" = 0 ] && echo stays || echo LEFT) ready"
	wait_ready_again() { [ "$(pod_ready pr | cut -c1)" = 1 ]; }
	wait_until 20 "ready again" wait_ready_again
	# codes: an unhealthy code takes the pod out of ready within 3 probes and does not restart it; a healthy one leaves it ready
	before_id=$cid
	local started_pre
	started_pre=$(mx "$mm" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	for code in 400 404 500 slow; do
		mx "$mm" docker exec "$cid" sh -c "echo $code > /tmp/ready" </dev/null
		ok=0
		local t_fail
		t_fail=$(mono_ms)
		for i in $(seq 1 450); do
			st=$(pod_ready pr)
			if [ "${st%% *}" = 0 ]; then ok=1; break; fi
			sleep 0.1
		done
		[ "${st#* }" = running ] || ok=0
		verdict COR-212 "$ok" "a ready probe answered with '$code' (3 consecutive failures at the 5 s cadence, a 2 s time-out; 'slow' is a reply after 3 s) takes the pod out of ready and back to status running within 45 s: $(($(mono_ms) - t_fail)) ms (status ${st#* })"
		mx "$mm" docker exec "$cid" sh -c "echo 200 > /tmp/ready" </dev/null
		ok=0
		t_fail=$(mono_ms)
		for i in $(seq 1 200); do
			st=$(pod_ready pr)
			if [ "${st%% *}" = 1 ]; then ok=1; break; fi
			sleep 0.1
		done
		verdict COR-212 "$ok" "after '$code' the answer 200 makes it ready again within 20 s (one success is enough): $(($(mono_ms) - t_fail)) ms"
	done
	for code in 204 302 399; do
		mx "$mm" docker exec "$cid" sh -c "echo $code > /tmp/ready" </dev/null
		ok=1
		for i in $(seq 1 40); do
			st=$(pod_ready pr)
			[ "${st%% *}" = 1 ] || { ok=0; break; }
			sleep 1
		done
		verdict COR-212 "$ok" "a ready probe answered with $code (2xx and 3xx are healthy) leaves the pod ready for 40 s (8 probes): ${st#* }"
	done
	mx "$mm" docker exec "$cid" sh -c "echo 200 > /tmp/ready" </dev/null
	[ "$(ctns_on "$mm" | awk '$2 ~ /^pr\// {print $1}')" = "$before_id" ] && ok=1 || ok=0
	[ "$(mx "$mm" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)" = "$started_pre" ] || ok=0
	verdict COR-212 "$ok" "no ready failure restarted the container (id $before_id before, $(ctns_on "$mm" | awk '$2 ~ /^pr\// {print $1}') after; process start time $started_pre before, $(mx "$mm" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null) after)"
	# the live probe: failing for good -> the container is restarted (a new container or a new start time)
	local started0 started1
	started0=$(mx "$mm" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	mx "$mm" docker exec "$cid" sh -c "echo 500 > /tmp/live" </dev/null
	ok=0
	for i in $(seq 1 150); do
		for m in m1 m2 m3; do
			now=$(ctns_on "$m" | awk '$2 ~ /^pr\// {print $1}')
			[ -n "$now" ] || continue
			if [ "$now" != "$before_id" ]; then ok=1; started1="new container $now"; else
				[ "$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$now" </dev/null)" != "$started0" ] && { ok=1; started1="the same container restarted (start time $started0 -> changed)"; }
			fi
		done
		[ "$ok" = 1 ] && break
		sleep 1
	done
	verdict COR-212 "$ok" "a live probe failing for good (500) restarts the one-pod app's container (new id or new start time) within 150 s (3 failures at 10 s expected): ${i} s ${started1:-}"
	nca_on m1 app remove pr >>"$LOG" 2>&1
	note COR-212 "not checked here: 20 requests per second through a 3-pod route while one pod is toggled (the in-process test and the sg*/r82 streams of COR-213 and COR-082 cover traffic), a refused connection, an app without health (TCP check), the negative controls (builds)"
	return 0
}

# ── BACKUP: COR-124 ─────────────────────────────────────────────────────────────────────────

step_backup() {
	local ok n pid t0 t1 rc ids0 ids1 fresh
	rm -f "$WORK/deploys.log"
	# two apps, three revisions before the backup
	for v in 1 2 3; do
		sdk_host '
import os
from nabedra_container_apps import Cluster, App, PodSpec, Route
spec = PodSpec("busybox:stable", cpu=0.05, memory="48Mi", health="/", command=["sh", "-c", "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"])
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    c.deploy(App("bka", pod_spec=spec, scale=2, routes=[Route("bka.b2.test", path="/v'"$v"'", https=False)]), App("bkb", pod_spec=spec, scale=2))' >>"$LOG" || { fail COR-124 "the first deploys failed"; return 1; }
	done
	wait_bk_ready() { app_ready bka 2 && app_ready bkb 2; }
	wait_until 120 "bka, bkb ready" wait_bk_ready || { fail COR-124 "bka and bkb never became ready"; return 1; }
	ids0="$(ids_of bka) $(ids_of bkb)"
	local rev_before
	rev_before=$(nca_q app history bka | python3 -c 'import json,sys; d=json.load(sys.stdin); i=d["items"] if isinstance(d,dict) else d; print(len(i), max(r["id"] for r in i))')
	log "COR-124 history of bka before the backup (entries, newest id): $rev_before"
	# a deploy loop (every 100 ms) through the SDK on the host, both apps changed in each call
	cat >"$WORK/bkloop.py" <<'PY'
import os, sys, time
from nabedra_container_apps import Cluster, App, PodSpec, Route
spec = PodSpec("busybox:stable", cpu=0.05, memory="48Mi", health="/", command=["sh", "-c", "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"])
stop = sys.argv[1]
k = 100
ok = bad = 0
out = open(sys.argv[2], "w", buffering=1)
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    while not os.path.exists(stop):
        k += 1
        s = 2 + k % 2
        t = time.time()
        try:
            d = c.deploy(App("bka", pod_spec=spec, scale=s, routes=[Route("bka.b2.test", path=f"/v{k}", https=False)]), App("bkb", pod_spec=spec, scale=s))
            ok += 1
            out.write(f"{int(t*1000)} ok {k} {d.revision}\n")
        except Exception as e:
            bad += 1
            out.write(f"{int(t*1000)} fail {k} {type(e).__name__} {str(e)[:100]}\n")
        time.sleep(max(0, 0.1 - (time.time() - t)))
out.write(f"done ok={ok} fail={bad}\n")
PY
	rm -f "$WORK/bkloop.stop"
	env PYTHONPATH="$ROOT/sdk/python/src" PYTHONDONTWRITEBYTECODE=1 "NCA_ENDPOINT=https://$(ip_of m1):7400" "NCA_API_KEY=$(cat "$KEY_FILE")" \
		python3 "$WORK/bkloop.py" "$WORK/bkloop.stop" "$WORK/deploys.log" >>"$LOG" 2>&1 &
	pid=$!
	sleep 5
	rm -f "$WORK/bk124.db"
	t0=$(now_ms)
	mx m2 rm -f /root/bk124.db </dev/null
	nca_on m2 cluster backup -o /root/bk124.db >"$WORK/bk124.m2.out" 2>&1
	rc=$?
	t1=$(now_ms)
	if [ "$rc" = 0 ]; then
		docker cp "$(ctr m2):/root/bk124.db" "$WORK/bk124.db" >>"$LOG" 2>&1
		verdict COR-124 1 "nca cluster backup through the controller m2 that is not a voter exited 0 after $((t1 - t0)) ms while 1 deploy per 100 ms of both apps ran"
	else
		verdict COR-124 0 "nca cluster backup through the controller m2 that is not a voter (the record: any machine) exited $rc: $(head -c 220 "$WORK/bk124.m2.out" | tr '\n' ' ')"
		# the backup is then taken through the context (m1, a voter) so that the rest of the criteria can be measured
		t0=$(now_ms)
		hnca cluster backup -o "$WORK/bk124.db" >>"$LOG" 2>&1 && ok=1 || ok=0
		t1=$(now_ms)
		verdict COR-124 "$ok" "nca cluster backup through the context (m1, the voter) while the same deploys ran: $([ "$ok" = 1 ] && echo "exit 0 after $((t1 - t0)) ms" || echo failed)"
	fi
	sleep 3
	touch "$WORK/bkloop.stop"
	wait "$pid" 2>/dev/null
	n=$(tail -1 "$WORK/deploys.log")
	grep -q ' fail ' "$WORK/deploys.log" && ok=0 || ok=1
	verdict COR-124 "$ok" "every concurrent deploy succeeded: $(grep -c ' ok ' "$WORK/deploys.log") ok, $(grep -c ' fail ' "$WORK/deploys.log") failed ($(grep ' fail ' "$WORK/deploys.log" | head -1))"
	[ "$(head -c 15 "$WORK/bk124.db")" = "SQLite format 3" ] && ok=1 || ok=0
	verdict COR-124 "$ok" "the backup file is an SQLite database ($(stat -c %s "$WORK/bk124.db") bytes); the deploy loop: $n"
	# restore on a fresh machine as the inspection tool: m4 is the spare
	fresh=m4
	mx m1 rm -f /root/ra124.json </dev/null
	nca_on m1 cluster restore-authority --out /root/ra124.json >>"$LOG" 2>&1
	docker cp "$(ctr m1):/root/ra124.json" "$WORK/ra124.json" >>"$LOG" 2>&1
	docker cp "$WORK/bk124.db" "$(ctr $fresh):/root/bk124.db" >>"$LOG" 2>&1
	docker cp "$WORK/ra124.json" "$(ctr $fresh):/root/ra124.json" >>"$LOG" 2>&1
	local sha
	sha=$(sha256sum "$WORK/ra124.json" | cut -c1-64)
	(umask 077 && MX_TIMEOUT=300 nca_on $fresh init --name inspect --advertise "$(ip_of $fresh):7400" --restore /root/bk124.db --restore-authority /root/ra124.json --restore-authority-sha256 "$sha" >"$WORK/inspect-init.json" 2>>"$LOG") && ok=1 || ok=0
	verdict COR-124 "$ok" "the backup restores on the fresh machine $fresh (inspection tool)"
	[ "$ok" = 1 ] || { mx $fresh nca uninstall --purge >>"$LOG" 2>&1 </dev/null; mx $fresh nca install >>"$LOG" 2>&1 </dev/null; return 0; }
	# the analysis runs on m4's CLI (the restored cluster answers there)
	local hist
	hist() { nca_on $fresh app history "$1"; }
	python3 - "$(hist bka | tr -d '\n')" "$(hist bkb | tr -d '\n')" "$(nca_on $fresh app get bka | tr -d '\n')" "$(nca_on $fresh app get bkb | tr -d '\n')" "$rev_before" >"$WORK/bk-analyse.out" 2>&1 <<'PY' && ok=1 || ok=0
import json, sys
ha, hb, ga, gb = (json.loads(x) for x in sys.argv[1:5])
ha = ha["items"] if isinstance(ha, dict) else ha
hb = hb["items"] if isinstance(hb, dict) else hb
n_before, max_before = (int(x) for x in sys.argv[5].split())
spec = lambda d: d.get("spec", d)
bad = []
ids_a = sorted(r["id"] for r in ha)
ids_b = sorted(r["id"] for r in hb)
if len(ha) < n_before or max_before not in ids_a: bad.append(f"the restored history of bka ({len(ha)} entries, newest {ids_a[-1] if ids_a else None}) lacks entries acknowledged before the backup ({n_before}, newest {max_before})")
newest_a, newest_b = max(ha, key=lambda r: r["id"]), max(hb, key=lambda r: r["id"])
if newest_a["id"] != newest_b["id"]: bad.append(f"the newest history entries of the two apps differ: bka {newest_a['id']}, bkb {newest_b['id']} (a mix of two deploys)")
sa, sb = spec(newest_a), spec(newest_b)
for name, cur, ent in (("bka", ga, sa), ("bkb", gb, sb)):
    c = spec(cur)
    if c.get("scale") != ent.get("scale") or c.get("routes") != ent.get("routes"): bad.append(f"{name}: the restored declaration differs from its newest history entry")
path = (sa.get("routes") or [{}])[0].get("path", "")
k = int(path[2:]) if path.startswith("/v") and path[2:].isdigit() else None
if k is not None and k > 100 and not (sa["scale"] == sb["scale"] == 2 + k % 2): bad.append(f"mixed state: bka at deploy {k} has scale {sa['scale']} but bkb scale {sb['scale']} (want {2 + k % 2} for both)")
print(f"restored: bka {len(ha)} history entries (newest {newest_a['id']}), bkb {len(hb)} (newest {newest_b['id']}); newest declaration: bka scale {sa.get('scale')} route {path}, bkb scale {sb.get('scale')}; before the backup bka had {n_before} entries up to {max_before}" + ("; " + "; ".join(bad) if bad else "; the two apps agree on one deploy, each declaration equals its newest history entry"))
sys.exit(1 if bad else 0)
PY
	verdict COR-124 "$ok" "$(cat "$WORK/bk-analyse.out")"
	mx $fresh nca uninstall --purge >>"$LOG" 2>&1 </dev/null
	mx $fresh nca install >>"$LOG" 2>&1 </dev/null
	wait_until 60 "socket on $fresh" mx $fresh test -S /run/nca/nca.sock
	ids1="$(ids_of bka) $(ids_of bkb)"
	note COR-124 "container ids before the loop ($ids0) are not compared with after: the loop itself changes the scale; pods of slot 0 and 1 are compared by COR-066's snapshots in step LIFE; not run: 20 seeds, a 3-node simulated cluster"
	nca_on m1 app remove bka >>"$LOG" 2>&1
	nca_on m1 app remove bkb >>"$LOG" 2>&1
	return 0
}

# ── RESTORE group: SEC-002, SEC-004, EDGE-003, EDGE-030 (and the steps that show EDGE-031, REC-028) ─────

# fingerprint M: one line that changes when the machine's identity files, cluster id, machine id, tokens or containers change.
fingerprint() {
	local m=$1 files cid mid toks ctn
	files=$(mx "$m" sh -c 'find /var/lib/nca/tls /etc/nca/config.json -type f 2>/dev/null | sort | xargs sha256sum | sha256sum | cut -c1-16' </dev/null)
	cid=$(nca_on "$m" cluster status | python3 "$HERE/lj.py" get id 2>/dev/null | cut -c1-12)
	mid=$(machine_id_of "$m" 2>/dev/null)
	toks=$(nca_on "$m" token list | python3 -c 'import json,sys; d=json.load(sys.stdin); i=d["items"] if isinstance(d,dict) else d; print(sorted((t.get("id","?"),t.get("uses_left"),t.get("revoked")) for t in i))' | sha256sum | cut -c1-8)
	ctn=$(mx "$m" docker ps -q --filter label=nca.op=instance </dev/null | sort | tr '\n' ' ' | sha256sum | cut -c1-8)
	printf 'files=%s cluster=%s machine=%s tokens=%s containers=%s' "$files" "$cid" "$mid" "$toks" "$ctn"
}

impostor_py() { cat <<'PY'
import socket, ssl, sys, threading
# impostor SERVER_CERT SERVER_KEY PORT LOGFILE [UPSTREAM host:port]: a TLS server that logs the decrypted request it receives,
# answers 401 itself, or (with UPSTREAM) forwards the request over TLS (no verification) and returns the answer.
cert, key, port, logf = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
up = sys.argv[5] if len(sys.argv) > 5 else None
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(cert, key)
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", port))
s.listen(16)
log = open(logf, "ab", buffering=0)
def handle(c):
    try:
        t = ctx.wrap_socket(c, server_side=True)
        t.settimeout(5)
        data = b""
        try:
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = t.recv(65536)
                if not chunk: break
                data += chunk
        except Exception:
            pass
        log.write(b"--- request\n" + data + b"\n")
        if up:
            h, p = up.split(":")
            uc = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); uc.check_hostname = False; uc.verify_mode = ssl.CERT_NONE
            with socket.create_connection((h, int(p)), timeout=5) as raw, uc.wrap_socket(raw) as u:
                u.sendall(data); u.settimeout(5)
                try: t.sendall(u.recv(65536))
                except Exception: pass
        else:
            t.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        t.close()
    except Exception as e:
        log.write(("--- handshake failed: %s\n" % e).encode())
while True:
    c, _ = s.accept()
    threading.Thread(target=handle, args=(c,), daemon=True).start()
PY
}

step_restore() {
	local ok out rc t0 gw id4 imp i
	no_app_containers() { [ "$(for m in m1 m2 m3; do ctns_on "$m"; done | wc -l)" = 0 ]; }
	wait_until 120 "no app containers" no_app_containers
	gw="$LIVE_SUBNET_PREFIX.1"
	local tok1 tokval
	# ---- SEC-002 on the fresh spare: expired and revoked invites
	[ "$(mx m4 test -S /run/nca/nca.sock </dev/null && echo up)" = up ] || { fail SEC-002 "m4 has no daemon socket"; return 1; }
	local before_n after_n
	before_n=$(nca_q machines | python3 "$HERE/lj.py" count)
	out=$(nca_on m1 machine invite --role worker --expires-in 1s) && tokval=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value)
	sleep 3
	printf '%s' "$tokval" | MX_TIMEOUT=60 mx m4 nca join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of m4):7400" >"$WORK/join-expired.out" 2>&1
	rc=$?
	after_n=$(nca_q machines | python3 "$HERE/lj.py" count)
	[ "$rc" != 0 ] && [ "$before_n" = "$after_n" ] && ok=1 || ok=0
	verdict SEC-002 "$ok" "an invite that expired 2 s earlier (--expires-in 1s): nca join on the fourth machine exits $rc; machines $before_n -> $after_n; message: $(head -c 160 "$WORK/join-expired.out" | tr '\n' ' ')"
	out=$(nca_on m1 machine invite --role worker) && tokval=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value)
	tok1=$(printf '%s' "$out" | python3 "$HERE/lj.py" get id 2>/dev/null)
	[ -n "$tok1" ] || tok1=$(nca_on m1 token list | python3 -c 'import json,sys; d=json.load(sys.stdin); i=d["items"] if isinstance(d,dict) else d; w=[t for t in i if "join" in str(t.get("scope"))]; print(w[-1]["id"])')
	nca_on m1 token revoke "$tok1" >>"$LOG" 2>&1 || fail SEC-002 "token revoke failed"
	printf '%s' "$tokval" | MX_TIMEOUT=60 mx m4 nca join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of m4):7400" >"$WORK/join-revoked.out" 2>&1
	rc=$?
	after_n=$(nca_q machines | python3 "$HERE/lj.py" count)
	[ "$rc" != 0 ] && [ "$before_n" = "$after_n" ] && ok=1 || ok=0
	verdict SEC-002 "$ok" "a revoked invite: nca join on the fourth machine exits $rc; machines $before_n -> $after_n; message: $(head -c 160 "$WORK/join-revoked.out" | tr '\n' ' ')"
	[ "$(mx m4 sh -c 'ls /var/lib/nca/tls 2>/dev/null | wc -l' </dev/null)" = 0 ] && ok=1 || ok=0
	verdict SEC-002 "$ok" "after both refusals the fourth machine has no files under /var/lib/nca/tls (no machine certificate or cluster key)"

	# ---- SEC-004: impostors at the joiner's --peer address (the host plays them, on the docker bridge gateway $gw)
	out=$(nca_on m1 machine invite --role worker --expires-in 15m --max-uses 5) && tokval=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value)
	local secret
	secret=$(printf '%s' "$tokval" | tail -c 24)
	(umask 077; printf '%s' "$tokval" >"$WORK/join-token")
	impostor_py >"$WORK/impostor.py"
	mkdir -p "$WORK/imp"
	openssl req -x509 -newkey rsa:2048 -nodes -keyout "$WORK/imp/self.key" -out "$WORK/imp/self.crt" -days 2 -subj "/CN=$(ip_of m1)" -addext "subjectAltName=IP:$gw,IP:$(ip_of m1)" >/dev/null 2>&1
	openssl req -x509 -newkey rsa:2048 -nodes -keyout "$WORK/imp/ca.key" -out "$WORK/imp/ca.crt" -days 2 -subj "/CN=test-ca" >/dev/null 2>&1
	openssl req -newkey rsa:2048 -nodes -keyout "$WORK/imp/srv.key" -out "$WORK/imp/srv.csr" -subj "/CN=$gw" >/dev/null 2>&1
	printf 'subjectAltName=IP:%s,IP:%s\n' "$gw" "$(ip_of m1)" >"$WORK/imp/ext"
	openssl x509 -req -in "$WORK/imp/srv.csr" -CA "$WORK/imp/ca.crt" -CAkey "$WORK/imp/ca.key" -CAcreateserial -out "$WORK/imp/srv.crt" -days 2 -extfile "$WORK/imp/ext" >/dev/null 2>&1
	# the test CA goes into the joiner's system trust store
	docker cp "$WORK/imp/ca.crt" "$(ctr m4):/usr/local/share/ca-certificates/test-ca.crt" >>"$LOG" 2>&1
	mx m4 update-ca-certificates >>"$LOG" 2>&1 </dev/null
	local fp_before
	fp_before=$(mx m4 sh -c 'find /var/lib/nca -type f | sort | tr "\n" " "' </dev/null)
	for imp in a:self c:ca d:proxy; do
		local kind=${imp%%:*} port log crt key upstream=""
		port=$((9440 + $(printf '%d' "'$kind") - 97))
		log="$WORK/imp/$kind.log"
		: >"$log"
		case $kind in
		a) crt=$WORK/imp/self.crt key=$WORK/imp/self.key ;;
		c) crt=$WORK/imp/srv.crt key=$WORK/imp/srv.key ;;
		d) crt=$WORK/imp/srv.crt key=$WORK/imp/srv.key upstream="$(ip_of m1):7400" ;;
		esac
		python3 "$WORK/impostor.py" "$crt" "$key" "$port" "$log" $upstream >/dev/null 2>&1 &
		local ipid=$!
		sleep 1
		t0=$(mono_ms)
		printf '%s' "$tokval" | MX_TIMEOUT=60 mx m4 nca join --peer "$gw:$port" --token-stdin --advertise "$(ip_of m4):7400" >"$WORK/imp/$kind.out" 2>&1
		rc=$?
		local ms=$(($(mono_ms) - t0))
		kill "$ipid" 2>/dev/null
		wait "$ipid" 2>/dev/null
		local hits files_now
		hits=$(grep -c -F "$secret" "$log")
		files_now=$(mx m4 sh -c 'find /var/lib/nca -type f | sort | tr "\n" " "' </dev/null)
		[ "$rc" != 0 ] && [ "$ms" -le 30000 ] && [ "$hits" = 0 ] && [ "$files_now" = "$fp_before" ] && [ "$(nca_q machines | python3 "$HERE/lj.py" count)" = "$before_n" ] && ok=1 || ok=0
		verdict SEC-004 "$ok" "impostor ($kind: $(case $kind in a) echo self-signed server;; c) echo certificate from a CA in the system trust store of the joiner;; d) echo TLS-terminating proxy in front of m1;; esac)): nca join exits $rc in ${ms} ms (limit 30000); the impostor's decrypted request log holds the token's secret $hits times (log $(wc -c <"$log") bytes: $(grep -c '^--- request' "$log") requests, $(grep -c 'handshake failed' "$log") failed handshakes); files under /var/lib/nca of the joiner unchanged: $([ "$files_now" = "$fp_before" ] && echo yes || echo "NO ($files_now)"); message: $(head -c 140 "$WORK/imp/$kind.out" | tr '\n' ' ')"
	done
	mx m4 sh -c 'rm -f /usr/local/share/ca-certificates/test-ca.crt; update-ca-certificates --fresh >/dev/null 2>&1; true' >/dev/null 2>&1 </dev/null
	# control: the same token against m1 enrols
	printf '%s' "$tokval" | MX_TIMEOUT=180 mx m4 nca join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of m4):7400" >>"$LOG" 2>&1 && ok=1 || ok=0
	wait_until 90 "4 machines active" machines_ready 4 || ok=0
	verdict SEC-004 "$ok" "control: the same join token against the real machine m1 enrols the joiner; 4 machines active"
	[ "$ok" = 1 ] || return 0
	note SEC-004 "not run: (b) a second nca cluster at the --peer address (the 4-machine limit leaves no machine for a second cluster at the same time as the joiner); the negative control (a build that accepts any certificate) is a build; the token secret is searched as its last 24 characters"

	# ---- EDGE-003 and EDGE-030 on the enrolled machine m4 and the init machine m1: refusals change nothing
	local ra sha fpm1 fpm2 fpm4 fp1 fp2 other_tok own_tok
	mx m1 rm -f /root/ra-own.json </dev/null
	nca_on m1 cluster restore-authority --out /root/ra-own.json >>"$LOG" 2>&1 || fail EDGE-030 "restore-authority export failed"
	mx m1 rm -f /root/bk-own.db </dev/null
	nca_on m1 cluster backup -o /root/bk-own.db >>"$LOG" 2>&1
	# a second cluster: needs its own machine; the only free one is m4's slot, so it is built on m4 after m4 leaves
	# (m4 leaves and is purged; init makes it the 1-machine cluster "other")
	MX_TIMEOUT=420 mx m4 nca machine leave >>"$LOG" 2>&1 </dev/null || { fail EDGE-003 "m4 could not leave"; return 0; }
	MX_TIMEOUT=300 mx m4 nca uninstall --purge >>"$LOG" 2>&1 </dev/null
	mx m4 nca install >>"$LOG" 2>&1 </dev/null
	wait_until 60 "socket on m4" mx m4 test -S /run/nca/nca.sock
	(umask 077 && MX_TIMEOUT=180 nca_on m4 init --name other --advertise "$(ip_of m4):7400" >"$WORK/other-init.json" 2>>"$LOG") || { fail EDGE-003 "second cluster init failed"; return 0; }
	other_tok=$(nca_on m4 machine invite --role worker | python3 "$HERE/lj.py" get value)
	mx m4 rm -f /root/bk-other.db /root/ra-other.json </dev/null
	nca_on m4 cluster backup -o /root/bk-other.db >>"$LOG" 2>&1
	mx m4 rm -f /root/ra-other.json </dev/null
	nca_on m4 cluster restore-authority --out /root/ra-other.json >>"$LOG" 2>&1
	for f in bk-other.db ra-other.json; do docker cp "$(ctr m4):/root/$f" "$WORK/$f" >>"$LOG" 2>&1; done
	for m in m1 m2; do
		for f in bk-other.db ra-other.json; do docker cp "$WORK/$f" "$(ctr $m):/root/$f" >>"$LOG" 2>&1; done
	done
	docker cp "$(ctr m1):/root/bk-own.db" "$WORK/bk-own.db" >>"$LOG" 2>&1
	docker cp "$(ctr m1):/root/ra-own.json" "$WORK/ra-own.json" >>"$LOG" 2>&1
	docker cp "$WORK/bk-own.db" "$(ctr m2):/root/bk-own.db" >>"$LOG" 2>&1
	docker cp "$WORK/ra-own.json" "$(ctr m2):/root/ra-own.json" >>"$LOG" 2>&1
	local m which rcs
	for m in m1 m2; do
		fpm1=$(fingerprint "$m")
		rcs=""
		for which in own other; do
			sha=$(sha256sum "$WORK/ra-$which.json" | cut -c1-64)
			MX_TIMEOUT=60 mx "$m" nca init --name restored --advertise "$(ip_of "$m"):7400" --restore "/root/bk-$which.db" --restore-authority "/root/ra-$which.json" --restore-authority-sha256 "$sha" >"$WORK/edge030-$m-$which.out" 2>&1 </dev/null
			rcs="$rcs $which=$?"
		done
		fpm2=$(fingerprint "$m")
		nca_on "$m" token create --scope read >/dev/null 2>>"$LOG" && ok=1 || ok=0
		case "$rcs" in *"=0"*) ok=0 ;; esac
		[ "$fpm1" = "$fpm2" ] || ok=0
		verdict EDGE-030 "$ok" "nca init --restore on the $([ "$m" = m1 ] && echo init || echo joined) machine $m with a backup of its own cluster and of the other one: exit codes$rcs (want non-zero); identity files, cluster id, machine id, tokens and container ids $([ "$fpm1" = "$fpm2" ] && echo unchanged || echo "CHANGED: $fpm1 -> $fpm2"); a write through $m commits: $([ "$ok" = 1 ] && echo yes || echo see log); message: $(head -c 150 "$WORK/edge030-$m-own.out" | tr '\n' ' ')"
	done
	own_tok=$(nca_on m1 machine invite --role worker | python3 "$HERE/lj.py" get value)
	fp1=$(fingerprint m1)
	fp2=$(fingerprint m2)
	local rc1 rc2 rc3 rc4
	MX_TIMEOUT=60 mx m1 nca init --name other2 --advertise "$(ip_of m1):7400" >"$WORK/edge003-init.out" 2>&1 </dev/null
	rc1=$?
	printf '%s' "$own_tok" | MX_TIMEOUT=60 mx m2 nca join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of m2):7400" >"$WORK/edge003-join-own.out" 2>&1
	rc2=$?
	printf '%s' "$other_tok" | MX_TIMEOUT=60 mx m2 nca join --peer "$(ip_of m4):7400" --token-stdin --advertise "$(ip_of m2):7400" >"$WORK/edge003-join-other.out" 2>&1
	rc3=$?
	[ "$rc1" != 0 ] && [ "$rc2" != 0 ] && [ "$rc3" != 0 ] && [ "$fp1" = "$(fingerprint m1)" ] && [ "$fp2" = "$(fingerprint m2)" ] && ok=1 || ok=0
	verdict EDGE-003 "$ok" "init on the init machine m1: exit $rc1; join on m2 with a fresh token of its own cluster: exit $rc2; with a token of the second cluster: exit $rc3 (all must be non-zero); identity files, cluster id, machine ids, tokens' uses_left and container ids of m1 and m2 unchanged: $([ "$fp1" = "$(fingerprint m1)" ] && [ "$fp2" = "$(fingerprint m2)" ] && echo yes || echo NO); message: $(head -c 150 "$WORK/edge003-init.out" | tr '\n' ' ')"
	# the second cluster is torn down; m4 goes back to a fresh machine
	MX_TIMEOUT=420 mx m4 nca machine leave >>"$LOG" 2>&1 </dev/null
	MX_TIMEOUT=300 mx m4 nca uninstall --purge >>"$LOG" 2>&1 </dev/null
	mx m4 nca install >>"$LOG" 2>&1 </dev/null
	wait_until 60 "socket on m4" mx m4 test -S /run/nca/nca.sock
	note EDGE-003 "the 'uses_left of the other cluster's token' and the negative control (a build without the check) are not shown; the second cluster is one machine built on m4 for this step and removed after it"
	note EDGE-030 "negative control (a build without the check) not run"
	note EDGE-031 "shown by scripts/live/run.sh stepB (changed, cut and extended copies refused on a fresh machine, the good copy restores); not by this script: 20 seeded offsets, the 64 trailer bytes, an empty file, a PNG, a later format"
	note REC-028 "joiners to a restored cluster stay active: run.sh stepB (60 s, not 5 min); the fencing of a surviving old voter and the persistent-volume slot rule need 5 machines and are not reached here (4-machine limit)"
	return 0
}

# ── VOLUMES: REC-020, COR-315 (local backing) ───────────────────────────────────────────────

vol_cmd() { # a pod with a 64 MiB seeded random file and its SHA-256 in /data, written once
	printf 'cd /data; if [ ! -f data.sha ]; then head -c 67108864 /dev/urandom > data.bin; sync; sha256sum data.bin > data.sha; sync; fi; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www'
}

# vol_state APP: "alloc machine container sha-ok sha-prefix inode ls" per running container of APP.
vol_state() {
	local m cid alloc src
	for m in m1 m2 m3; do
		machine_running "$m" || continue
		ctns_on "$m" | awk -v a="$1/" 'index($2, a) == 1 { print $1, $2 }' | while read -r cid alloc; do
			src=$(mx "$m" docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$cid" </dev/null)
			printf '%s %s %s %s %s %s %s\n' "$alloc" "$m" "$cid" \
				"$(mx "$m" docker exec "$cid" sh -c 'cd /data && sha256sum -c data.sha >/dev/null 2>&1 && echo ok || echo BAD' </dev/null)" \
				"$(mx "$m" docker exec "$cid" sh -c 'cut -c1-12 /data/data.sha' </dev/null)" \
				"$(mx "$m" stat -c %i "$src" </dev/null)" \
				"$(mx "$m" docker exec "$cid" sh -c 'ls /data | tr "\n" ,' </dev/null)"
		done
	done </dev/null | sort
}

step_volumes() {
	local ok op round i before after n bad
	app_json v20 2 "$(vol_cmd)" --volume /data:vol:persistent:256:noretain || { fail REC-020 "deploy of v20 failed"; return 1; }
	wait_v20() { [ "$(vol_state v20 | wc -l)" = 2 ] && ! vol_state v20 | grep -q BAD; }
	wait_until 120 "v20 files written" wait_v20
	sleep 5
	before=$(vol_state v20)
	log "REC-020 state before: $before"
	n=$(printf '%s\n' "$before" | awk '$4 == "ok"' | wc -l)
	[ "$n" = 2 ] && [ "$(printf '%s\n' "$before" | awk '{print $5}' | sort -u | wc -l)" = 2 ] && ok=1 || ok=0
	verdict REC-020 "$ok" "two slots each hold their own 64 MiB seeded file with its SHA-256 (checked by sha256sum -c inside the pod: $n of 2 ok; distinct digests: $(printf '%s\n' "$before" | awk '{print $5}' | sort -u | wc -l); each slot lists: $(printf '%s\n' "$before" | awk '{print $7}' | sort -u | tr '\n' ' '))"
	for op in daemon runtime; do
		for round in 1 2 3; do
			case $op in
			daemon) for m in m1 m2 m3; do mx "$m" systemctl restart nca >>"$LOG" 2>&1 </dev/null; done ;;
			runtime) for m in m1 m2 m3; do mx "$m" systemctl restart docker >>"$LOG" 2>&1 </dev/null; done ;;
			esac
			sleep 8
			wait_ok() { app_ready v20 2 && [ "$(vol_state v20 | wc -l)" = 2 ]; }
			wait_until 240 "v20 ready after $op restart $round" wait_ok
			after=$(vol_state v20)
			# alloc, machine, sha ok, digest, inode, listing must be equal (the container id may change with a runtime restart)
			[ "$(printf '%s\n' "$before" | awk '{print $1,$2,$4,$5,$6,$7}')" = "$(printf '%s\n' "$after" | awk '{print $1,$2,$4,$5,$6,$7}')" ] && [ -n "$after" ] && ok=1 || ok=0
			verdict REC-020 "$ok" "$op restart $round of 3 (on all three machines at once): both slots on the same machines, SHA-256 of both files ok, same digests, same inode of the host directory, only their own file; containers $(printf '%s\n' "$before" | awk '{print $3}' | tr '\n' ' ')-> $(printf '%s\n' "$after" | awk '{print $3}' | tr '\n' ' ')$([ "$ok" = 1 ] || echo "; DIFFERENCE: after: $after")"
		done
	done
	# the machine container restarted (systemd and the container runtime start again): the nearest to a reboot here
	local vm
	vm=$(printf '%s\n' "$before" | awk 'NR == 1 {print $2}')
	docker restart "$(ctr "$vm")" >>"$LOG" 2>&1
	wait_until 120 "socket on $vm" mx "$vm" test -S /run/nca/nca.sock
	events_restart "$vm"
	wait_ok() { app_ready v20 2 && [ "$(vol_state v20 | wc -l)" = 2 ]; }
	wait_until 300 "v20 ready after the restart of $vm" wait_ok
	after=$(vol_state v20)
	[ "$(printf '%s\n' "$before" | awk '{print $1,$2,$4,$5,$6,$7}')" = "$(printf '%s\n' "$after" | awk '{print $1,$2,$4,$5,$6,$7}')" ] && [ -n "$after" ] && ok=1 || ok=0
	verdict REC-020 "$ok" "restart of the machine container $vm (not a kernel reboot): both slots on the same machines, files ok, same inode, only their own file$([ "$ok" = 1 ] || echo "; DIFFERENCE: after: $after")"
	note REC-020 "cannot be shown here: a host reboot (the machine is a container; the restart above stops systemd, docker and the daemon and starts them again but not a kernel); not run: the negative control (a build that creates a fresh directory per start); the restarts are 3 of each kind as the record asks, done on all three machines at once"
	nca_on m1 app remove v20 >>"$LOG" 2>&1

	# ---- COR-315, local backing: 1 GiB -> 2 GiB -> 3 GiB with a 100 MiB file and a 50 MiB file
	local vid vm2 d0 d1 d2 cid0 gen0 t0 sz V315=v315-$$
	app_json "$V315" 1 "cd /data; [ -f a.bin ] || { head -c 104857600 /dev/urandom > a.bin; sync; sha256sum a.bin > a.sha; }; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www" --volume /data:vol:persistent:1024:noretain || { fail COR-315 "deploy of $V315 failed"; return 1; }
	vm2=$(ctn_ids $V315 | awk '{print $1}')
	vid=$(machine_id_of "$vm2")
	cid0=$(ctn_ids $V315 | awk '{print $2}')
	gen0=$(gen_of $V315)
	d0=$(nca_q machine get "$vid" | python3 -c 'import json,sys; print(json.load(sys.stdin)["resources"]["allocated"]["disk"])')
	t0=$(now_ms)
	python3 "$HERE/mkapp.py" $V315 --image busybox:stable --scale 1 --cpu 0.05 --mem 48 --health / --cmd "cd /data; [ -f a.bin ] || { head -c 104857600 /dev/urandom > a.bin; sync; sha256sum a.bin > a.sha; }; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www" --volume /data:vol:persistent:2048:noretain | on_m1 b2-$V315.json && deploy_file b2-$V315.json >>"$LOG" 2>&1
	sz=""
	for i in $(seq 1 50); do
		sz=$(nca_q volumes --app "$V315" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["items"][0]["volume"].get("size"))' 2>/dev/null)
		[ "$sz" = 2147483648 ] && break
		sleep 0.1
	done
	n=$(($(now_ms) - t0))
	[ "$sz" = 2147483648 ] && [ "$n" -le 5000 ] && ok=1 || ok=0
	verdict COR-315 "$ok" "local volume raised from 1 GiB to 2 GiB: volumes.get (nca volumes --app) reports ${sz:-nothing} bytes ${n} ms after the deploy started (want 2147483648 within 5000 ms)"
	d1=$(nca_q machine get "$vid" | python3 -c 'import json,sys; print(json.load(sys.stdin)["resources"]["allocated"]["disk"])')
	[ $((d1 - d0)) = 1073741824 ] && ok=1 || ok=0
	verdict COR-315 "$ok" "the disk allocated on $vm2 grew by $((d1 - d0)) bytes (want 1073741824)"
	sleep 5
	[ "$(ctn_ids $V315 | awk '{print $2}')" = "$cid0" ] && [ "$(gen_of $V315)" = "$gen0" ] && ok=1 || ok=0
	verdict COR-315 "$ok" "the pod keeps its container ($cid0 -> $(ctn_ids $V315 | awk '{print $2}')) and generation ($gen0 -> $(gen_of $V315))"
	mx "$vm2" docker exec "$cid0" sh -c 'cd /data && sha256sum -c a.sha >/dev/null 2>&1' </dev/null && ok=1 || ok=0
	verdict COR-315 "$ok" "the 100 MiB file's SHA-256 still matches after the growth"
	mx "$vm2" docker exec "$cid0" sh -c 'cd /data && head -c 52428800 /dev/urandom > b.bin && sync && sha256sum b.bin > b.sha' </dev/null
	python3 "$HERE/mkapp.py" $V315 --image busybox:stable --scale 1 --cpu 0.05 --mem 48 --health / --cmd "cd /data; [ -f a.bin ] || { head -c 104857600 /dev/urandom > a.bin; sync; sha256sum a.bin > a.sha; }; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www" --volume /data:vol:persistent:3072:noretain | on_m1 b2-$V315.json && deploy_file b2-$V315.json >>"$LOG" 2>&1
	sleep 5
	d2=$(nca_q machine get "$vid" | python3 -c 'import json,sys; print(json.load(sys.stdin)["resources"]["allocated"]["disk"])')
	mx "$vm2" docker exec "$cid0" sh -c 'cd /data && sha256sum -c a.sha >/dev/null 2>&1 && sha256sum -c b.sha >/dev/null 2>&1' </dev/null && ok=1 || ok=0
	[ $((d2 - d1)) = 1073741824 ] || ok=0
	verdict COR-315 "$ok" "1 GiB -> 3 GiB step 2: both files (100 MiB and 50 MiB) keep their SHA-256; allocated disk grew by $((d2 - d1)) bytes more (want 1073741824); container $(ctn_ids $V315 | awk '{print $2}') (was $cid0)"
	nca_on m1 app remove $V315 >>"$LOG" 2>&1
	note COR-315 "cannot be shown here: an external-backed volume on a loop device with a fake volume handler (no volume handler pod exists in this repo's live scripts and writing one with losetup and a handler protocol is beyond this run's budget: recorded as not reached, with mkfs, mount, resize2fs and df); the pod's df of a local volume does not change with the size (a directory, not a filesystem)"
	return 0
}

# ── MISC: u3 machine facts and placement, u2 refusal of a missing tag ────────────────────────

step_misc() {
	local ok out m id cpu mem disk want_disk n
	# COR-304: machine facts of machines started with --cpus 2 --memory 2g; allocatable; the cluster sums
	for m in m1 m2 m3; do
		id=$(machine_id_of "$m")
		out=$(nca_q machine get "$id" | python3 -c 'import json,sys; r=json.load(sys.stdin)["resources"]; c=r["capacity"]; a=r["allocatable"]; print(c["cpu"], c["memory"], c["disk"], a["cpu"], a["memory"], a["disk"])')
		set -- $out
		want_disk=$(mx "$m" df -B1 --output=size /var/lib/nca </dev/null | tail -1 | tr -d ' ')
		python3 - "$@" "$want_disk" <<'PY' >"$WORK/facts.out" && ok=1 || ok=0
import sys
cpu, mem, disk, acpu, amem, adisk, df = (float(x) for x in sys.argv[1:8])
bad = []
if cpu != 2.0: bad.append(f"CPU {cpu} (want 2.0, the cgroup cap)")
if mem != 2147483648: bad.append(f"memory {mem:.0f} (want 2 GiB)")
if abs(disk - df) > 1048576: bad.append(f"disk {disk:.0f} differs from df {df:.0f} by more than 1 MiB")
if abs(acpu - (cpu - 0.25)) > 1e-9: bad.append(f"allocatable CPU {acpu} (want capacity - 0.25)")
if abs(amem - (mem - 512 * 1048576 - 0.05 * mem)) > 1048576: bad.append(f"allocatable memory {amem:.0f} (want capacity - 512Mi - 5%)")
if abs(adisk - 0.9 * disk) > 1048576: bad.append(f"allocatable disk {adisk:.0f} (want 90% of capacity)")
print(f"capacity CPU {cpu}, memory {mem:.0f}, disk {disk:.0f} (df of /var/lib/nca {df:.0f}); allocatable CPU {acpu}, memory {amem:.0f}, disk {adisk:.0f}" + ("; " + "; ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
PY
		verdict COR-304 "$ok" "$m started with --cpus 2 --memory 2g on a host with $(nproc) CPUs: $(cat "$WORK/facts.out")"
	done
	python3 - "$(nca_q cluster resources | tr -d '\n')" "$(for m in m1 m2 m3; do nca_q machine get "$(machine_id_of $m)" | tr -d '\n'; echo; done)" >"$WORK/clres.out" <<'PY' && ok=1 || ok=0
import json, sys
cl = json.loads(sys.argv[1])
ms = [json.loads(l)["resources"] for l in sys.argv[2].splitlines() if l.strip()]
bad = []
for k in ("capacity", "allocatable"):
    for r in ("cpu", "memory", "disk"):
        t = sum(m[k][r] for m in ms)
        if abs(cl[k][r] - t) > 1e-6: bad.append(f"{k} {r}: cluster {cl[k][r]} against the sum {t}")
print(f"cluster resources against the sums of the {len(ms)} machines: capacity CPU {cl['capacity']['cpu']}, memory {cl['capacity']['memory']}; " + ("; ".join(bad) if bad else "capacity and allocatable of CPU, memory and disk equal the sums exactly"))
sys.exit(1 if bad else 0)
PY
	verdict COR-304 "$ok" "$(cat "$WORK/clres.out")"
	# six pods of one app spread 2/2/2; three one-pod apps pack on one machine
	app_json sp6 6 "$(web_cmd sp6 1 trap)" || { fail COR-307 "deploy of sp6 failed"; return 1; }
	out=$(for m in m1 m2 m3; do printf '%s=%s ' "$m" "$(ctns_on "$m" | grep -c ' sp6/')"; done)
	[ "$out" = "m1=2 m2=2 m3=2 " ] && ok=1 || ok=0
	verdict COR-307 "$ok" "6 small pods of one app land $out (want 2, 2, 2)"
	nca_on m1 app remove sp6 >>"$LOG" 2>&1
	for i in 1 2 3; do app_json "pk$i" 1 "$(web_cmd pk$i 1 trap)" || fail COR-307 "deploy of pk$i failed"; done
	out=$(for i in 1 2 3; do for m in m1 m2 m3; do [ "$(ctns_on "$m" | grep -c " pk$i/")" -ge 1 ] && printf '%s ' "$m"; done; done)
	[ "$(printf '%s\n' $out | sort -u | wc -l)" = 1 ] && ok=1 || ok=0
	verdict COR-307 "$ok" "three apps of scale 1 land on: $out(want one machine while it has room)"
	for i in 1 2 3; do nca_on m1 app remove "pk$i" >>"$LOG" 2>&1; done
	# a tag that does not exist: refused at the declaration, nothing created
	python3 "$HERE/mkapp.py" notag --image alpine:no-such-tag-b2 --scale 1 --cpu 0.05 --mem 48 --cmd "sleep 1000" | on_m1 b2-notag.json
	local rev0 rc
	rev0=$(cluster_rev)
	mx m1 nca app deploy -f /tmp/b2-notag.json >"$WORK/notag.out" 2>&1 </dev/null
	rc=$?
	[ "$rc" != 0 ] && [ "$(cluster_rev)" = "$rev0" ] && ! nca_q app get notag >/dev/null 2>&1 && [ "$(for m in m1 m2 m3; do mx "$m" docker ps -a --filter name=notag -q </dev/null; done | wc -l)" = 0 ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "deploy of an image tag that does not exist: exit $rc, cluster revision $rev0 -> $(cluster_rev), no app, no container; message: $(head -c 200 "$WORK/notag.out" | tr '\n' ' ')"
	return 0
}

# ── STATUS: FT-036 ──────────────────────────────────────────────────────────────────────────

# status_samples NAME SECONDS MACHINES...: every 10 s, `nca --json status` on each running machine, with the time it took.
status_samples() {
	local name=$1 secs=$2 end m t0 rc ms
	shift 2
	end=$(($(date +%s) + secs))
	: >"$WORK/$name.samples"
	while [ "$(date +%s)" -lt "$end" ]; do
		for m in "$@"; do
			t0=$(now_ms)
			mx "$m" nca --json status >"$WORK/$name.one" 2>>"$LOG" </dev/null
			rc=$?
			ms=$(($(now_ms) - t0))
			python3 - "$m" "$rc" "$ms" "$WORK/$name.one" >>"$WORK/$name.samples" <<'PY'
import json, sys, time
m, rc, ms, path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
try:
    d = json.load(open(path))
except Exception:
    d = {}
loc = d.get("local") or {}
age = None
for k, v in list(loc.items()) + list((d.get("cluster") or {}).items()):
    if "age" in k and isinstance(v, (int, float)):
        age = v / 1000 if k.endswith("_ms") else v
print(int(time.time() * 1000), m, rc, ms, loc.get("role"), loc.get("leader") or loc.get("leader_addr"), age, sorted(k for k in loc if "age" in k or "view" in k))
PY
		done
		sleep 10
	done
}

status_phase_verdict() { # NAME TEXT: every sample returned within 2 s, exit 0, role and leader present; the age grows ~10 s on a cut-off machine
	python3 - "$WORK/$1.samples" "${2:-}" "${3:-}" <<'PY'
import sys
rows = [l.split(None, 7) for l in open(sys.argv[1]) if l.strip()]
bad = []
n = len(rows)
if n < 10: bad.append(f"only {n} samples")
slow = [r for r in rows if int(r[3]) > 2000]
failed = [r for r in rows if r[2] != "0"]
norole = [r for r in rows if r[4] == "None"]
noage = [r for r in rows if r[6] == "None"]
# a voter without quorum may have no leader; a member must still show the last known one
noleader = [r for r in rows if r[5] == "None" and r[4] == "member"]
if slow: bad.append(f"{len(slow)} calls over 2 s (slowest {max(int(r[3]) for r in slow)} ms)")
if failed: bad.append(f"{len(failed)} calls exited non-zero")
if norole: bad.append(f"{len(norole)} answers without a role")
if noleader: bad.append(f"{len(noleader)} member answers without a last known leader (machines: {sorted({r[1] for r in noleader})})")
if noage: bad.append(f"{len(noage)} answers without a view age (fields: {rows[0][7].strip() if rows else ''})")
cut = sys.argv[3]
growth = ""
if cut:
    ages = [(int(r[0]), float(r[6])) for r in rows if r[1] == cut and r[6] != "None"]
    steps = [(b[1] - a[1]) for a, b in zip(ages, ages[1:])]
    if steps:
        growth = f"; view age of {cut} grew {min(steps):.1f} to {max(steps):.1f} per call (want 10 +- 2)"
        if not all(8 <= s <= 12 for s in steps): bad.append("view age growth outside 10 +- 2")
    else:
        bad.append("no view-age samples on the cut-off machine")
mx = max((int(r[3]) for r in rows), default=0)
print(f"{n} calls on {sorted({r[1] for r in rows})}, slowest {mx} ms, {len(failed)} non-zero exits, roles {sorted({r[4] for r in rows})}, leaders seen {sorted({r[5] for r in rows})}{growth}" + ("; " + "; ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
PY
}

step_status() {
	local ok secs=${STATUS_SECONDS:-300} id4 v
	# a third voter: m4 joins as a controller (it is the spare; it stays a controller until the end of the run)
	# (a rerun on a cluster that already has m4 as the third voter does not join it again)
	if ! { machines_ready 4 >/dev/null 2>&1 && [ "$(nca_q cluster status | python3 "$HERE/lj.py" len voter_ids)" = 3 ]; }; then
		join_blk2 m4 controller || { fail FT-036 "m4 could not join as a controller"; return 1; }
	fi
	wait_until 120 "4 machines" machines_ready 4 || { fail FT-036 "m4 not active"; return 1; }
	wait_v3() { [ "$(nca_q cluster status | python3 "$HERE/lj.py" len voter_ids)" = 3 ]; }
	wait_until 120 "3 voters" wait_v3 || { fail FT-036 "no third voter"; return 1; }
	# phase 1: two voters stopped for $secs s
	local leader
	leader=$(nca_q cluster status | python3 "$HERE/lj.py" get leader_id)
	log "FT-036 leader $leader"
	mx m2 systemctl stop nca >>"$LOG" 2>&1 </dev/null
	mx m4 systemctl stop nca >>"$LOG" 2>&1 </dev/null
	sleep 5
	status_samples ft036a "$secs" m1 m3 &
	local sp=$!
	wait "$sp"
	out=$(status_phase_verdict ft036a "") && ok=1 || ok=0
	verdict FT-036 "$ok" "phase 1, 2 of 3 voters (m2, m4) stopped for ${secs} s, no quorum, nca status every 10 s on m1 (the running voter) and m3 (member): $out"
	mx m2 systemctl start nca >>"$LOG" 2>&1 </dev/null
	mx m4 systemctl start nca >>"$LOG" 2>&1 </dev/null
	wait_v3b() { nca_q cluster status >/dev/null 2>&1 && [ "$(nca_q machines | python3 "$HERE/lj.py" machines-ready 4 && echo y)" = y ]; }
	wait_until 180 "quorum back" wait_v3b
	# phase 2: m3 (a member) cut off from every voter by blackhole routes
	for v in m1 m2 m4; do mx m3 ip route add blackhole "$(ip_of $v)/32" >>"$LOG" 2>&1 </dev/null; done
	sleep 3
	status_samples ft036b "$secs" m3 m1 &
	sp=$!
	wait "$sp"
	out=$(status_phase_verdict ft036b "" m3) && ok=1 || ok=0
	verdict FT-036 "$ok" "phase 2, the member m3 cut off from every voter for ${secs} s (blackhole routes), nca status every 10 s on m3 and m1: $out"
	for v in m1 m2 m4; do mx m3 ip route del blackhole "$(ip_of $v)/32" >>"$LOG" 2>&1 </dev/null; done
	wait_until 120 "m3 back" machines_up 4
	python3 - "$WORK/ft036a.samples" "$WORK/ft036b.samples" >"$WORK/ft036.member" <<'PY' && ok=1 || ok=0
import sys
rows = []
for f in sys.argv[1:]:
    rows += [l.split(None, 7) for l in open(f) if l.strip() and l.split(None, 7)[1] == "m3"]
withl = [r for r in rows if r[5] != "None"]
aged = [r for r in rows if r[6] != "None"]
leaders = sorted({r[5] for r in withl})
print(f"the member m3 answered {len(rows)} times over both phases (no quorum; cut off from every voter): {len(withl)} of {len(rows)} answers name a leader ({leaders}), {len(aged)} of {len(rows)} give the view age, {sum(1 for r in rows if r[2] != '0')} exited non-zero, slowest {max((int(r[3]) for r in rows), default=0)} ms")
sys.exit(0 if len(rows) >= 60 and len(withl) == len(rows) and len(aged) == len(rows) else 1)
PY
	verdict FT-036 "$ok" "the worker's answers: $(cat "$WORK/ft036.member") (want at least 60 answers and every one with the last known leader and the view age)"
	note FT-036 "this run has 4 machines (3 voters, 1 member), the record asks 5 (3 voters, 2 members); the negative control (a build that reads status through the leader) is not run"
	return 0
}

# ── STRESS: FT-006 ──────────────────────────────────────────────────────────────────────────

stress_cmd() { # spin on every core, hold memory, write 1 GiB files
	printf 'n=$(nproc); i=0; while [ $i -lt $n ]; do (while :; do :; done) & i=$((i+1)); done; (while :; do dd if=/dev/zero of=/tmp/f bs=1M count=1024 conv=fsync 2>/dev/null; rm -f /tmp/f; done) & mkdir -p /dev/shm/m; (dd if=/dev/zero of=/dev/shm/m/x bs=1M count=$((%d)) 2>/dev/null; sleep 100000) & mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' "$1"
}

step_stress() {
	local ok secs=${STRESS_SECONDS:-600} ids cpu mem t0 n bad leaders w m
	machines_ready 4 >/dev/null 2>&1 || { join_blk2 m4 controller; wait_until 120 "4 machines" machines_ready 4; }
	# the available figures of every machine, as machine get reports them
	read -r cpu mem <<<"$(for m in m1 m2 m4; do nca_q machine get "$(machine_id_of $m)" | python3 -c 'import json,sys; a=json.load(sys.stdin)["resources"]["available"]; print(a["cpu"], a["memory"])'; done | sort -n | head -1)"
	log "FT-036/FT-006 smallest available: cpu $cpu memory $mem"
	python3 "$HERE/mkapp.py" stress --image busybox:stable --scale 3 --cpu "$cpu" --mem "$(python3 -c "print(int($mem) // 1048576)")" --health / --cmd "$(stress_cmd $(($(python3 -c "print(int($mem) // 1048576)") - 120)))" | on_m1 b2-stress.json
	nca_on m1 app deploy -f /tmp/b2-stress.json --wait 240s >>"$LOG" 2>&1 || log "stress deploy returned non-zero"
	ids=$(nca_q app pods stress | python3 -c 'import json,sys; print(" ".join(sorted(p["machine_id"] for p in json.load(sys.stdin)["items"])))')
	log "FT-006 pods on: $ids"
	cat >"$WORK/stress-sampler.sh" <<'SH'
#!/usr/bin/env bash
# stress-sampler.sh SECONDS OUT: once per second one status read and one write (a secret set) through m1
secs=$1; out=$2; end=$(( $(date +%s) + secs ))
: >"$out"
while [ "$(date +%s)" -lt "$end" ]; do
	t=$(date +%s%3N)
	l=$(timeout 10 docker exec -i "$3" nca --json cluster status 2>/dev/null </dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("leader_id"), d.get("quorum_available"))' 2>/dev/null)
	w=$(printf 'v%s' "$t" | timeout 10 docker exec -i "$3" nca --json secret set stress-w --value-stdin 2>&1 >/dev/null; echo "rc=$?")
	echo "$t leader=${l:-none} write=${w##*rc=}" >>"$out"
	sleep 0.7
done
SH
	bash "$WORK/stress-sampler.sh" "$secs" "$WORK/stress.samples" "$(ctr m1)" &
	local sp=$!
	wait "$sp"
	n=$(wc -l <"$WORK/stress.samples")
	leaders=$(awk '{print $2}' "$WORK/stress.samples" | sort | uniq -c | tr '\n' ' ')
	bad=$(awk '$NF != "write=0"' "$WORK/stress.samples" | wc -l)
	[ "$n" -ge $((secs / 2)) ] && [ "$(awk '{print $2}' "$WORK/stress.samples" | sort -u | wc -l)" = 1 ] && ! grep -q 'leader=none' "$WORK/stress.samples" && ok=1 || ok=0
	verdict FT-006 "$ok" "$secs s of full-load pods (cpu $cpu, memory $mem bytes each on every voter, busy loops on every core, 1 GiB file writes in a loop, memory held): $n samples of leader and quorum (leaders: $leaders)"
	[ "$bad" = 0 ] && ok=1 || ok=0
	verdict FT-006 "$ok" "$n writes (secret set) one per ~1 s through m1: $bad did not commit ($(awk '$NF != "write=0"' "$WORK/stress.samples" | head -2 | tr '\n' ' '))"
	nca_on m1 app remove stress >>"$LOG" 2>&1
	nca_on m1 secret remove stress-w >>"$LOG" 2>&1
	note FT-006 "the negative control (plain containers without limits causing a leader change) is not run: it would also stop the machines' daemons and cannot be shown safely here"
	return 0
}

# ── METRICS: COR-127 ────────────────────────────────────────────────────────────────────────

# metrics_json: one JSON object with the pod, app, machine and cluster views of the burn and idle apps, read through the SDK.
metrics_json() {
	sdk_host '
import json, os
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    out = {"pods": {}, "apps": {}, "machines": {}}
    for app in ("burn", "idle"):
        try:
            out["pods"][app] = [{"id": p.id, "machine": p.machine_id, "cpu": p.cpu_usage, "mem": p.memory_usage, "status": p.status} for p in c.apps.pods(app)]
            m = c.apps.metrics(app)
            out["apps"][app] = {"cpu": m.cpu_usage, "mem": m.memory_usage, "custom": m.custom, "ts": m.timestamp.timestamp()}
        except Exception as e:
            out["apps"][app] = {"error": str(e)[:80]}
    for mach in c.machines.list():
        m = c.machines.metrics(mach.id)
        out["machines"][mach.id] = {"cpu": m.cpu_usage, "mem": m.memory_usage}
    m = c.metrics()
    out["cluster"] = {"cpu": m.cpu_usage, "mem": m.memory_usage}
    print(json.dumps(out))'
}

step_metrics() {
	local ok out i t0 json burn idle
	local spec='mkdir -p /www; echo ok > /www/index.html; httpd -p 8080 -h /www; exec awk "BEGIN { s = sprintf(\"%1048576s\", \"x\"); for (i = 0; i < 256; i++) a[i] = s; for (;;) j++ }"'
	python3 "$HERE/mkapp.py" burn --image busybox:stable --scale 2 --cpu 0.5 --mem 320 --health / --cmd "$spec" | python3 -c 'import json,sys; d=json.load(sys.stdin); d["pod_spec"]["max_cpu"]=0.5; print(json.dumps(d))' | on_m1 b2-burn.json
	python3 "$HERE/mkapp.py" idle --image busybox:stable --scale 1 --cpu 0.05 --mem 48 --health / --cmd "$(web_cmd idle 1 trap)" | on_m1 b2-idle.json
	deploy_file b2-burn.json 150 >>"$LOG" 2>&1 || { fail COR-127 "deploy of burn failed"; return 1; }
	deploy_file b2-idle.json 150 >>"$LOG" 2>&1 || { fail COR-127 "deploy of idle failed"; return 1; }
	t0=$(now_ms)
	ok=0
	for i in $(seq 1 30); do
		json=$(metrics_json)
		if python3 - "$json" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
b = d["pods"].get("burn", [])
i = d["pods"].get("idle", [])
good = len(b) == 2 and all(p["cpu"] is not None and 0.4 <= p["cpu"] <= 0.6 and p["mem"] is not None and 240 * 2**20 <= p["mem"] <= 280 * 2**20 for p in b) and len(i) == 1 and i[0]["cpu"] is not None and i[0]["cpu"] < 0.05
sys.exit(0 if good else 1)
PY
		then ok=1; break; fi
		sleep 3
	done
	verdict COR-127 "$ok" "two pods burning 0.5 core (a 0.5 cpu cap) and holding 256 MiB, one idle pod: all in the record's ranges (0.4 to 0.6 core, 240 to 280 MiB, idle below 0.05) $(($(now_ms) - t0)) ms after the deploy was ready (limit 90000); last reading: $(printf '%s' "$json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print([(p["cpu"], p["mem"] and p["mem"]//2**20) for p in d["pods"]["burn"]], [(p["cpu"], p["mem"] and p["mem"]//2**20) for p in d["pods"]["idle"]])' 2>&1)"
	# the views agree within 10 %
	json=$(metrics_json)
	python3 - "$json" <<'PY' >"$WORK/metrics.agree" && ok=1 || ok=0
import json, sys
d = json.loads(sys.argv[1])
bad = []
for app in ("burn", "idle"):
    pc = sum(p["cpu"] or 0 for p in d["pods"][app]); pm = sum(p["mem"] or 0 for p in d["pods"][app])
    a = d["apps"][app]
    if abs((a["cpu"] or 0) - pc) > max(0.1 * pc, 0.03): bad.append(f"{app}: app view CPU {a['cpu']} against the pods' sum {pc:.3f}")
    if abs((a["mem"] or 0) - pm) > 0.1 * pm: bad.append(f"{app}: app view memory {a['mem']} against the pods' sum {pm}")
mc = sum((d["pods"]["burn"] + d["pods"]["idle"])[k]["cpu"] or 0 for k in range(len(d["pods"]["burn"] + d["pods"]["idle"])))
msum = sum(m["cpu"] or 0 for m in d["machines"].values())
if abs(msum - mc) > max(0.1 * mc, 0.05): bad.append(f"machine views CPU sum {msum:.3f} against the pods' sum {mc:.3f}")
if abs((d["cluster"]["cpu"] or 0) - mc) > max(0.1 * mc, 0.05): bad.append(f"cluster view CPU {d['cluster']['cpu']} against the pods' sum {mc:.3f}")
print(f"pod, app, machine and cluster views: cluster CPU {d['cluster']['cpu']} memory {d['cluster']['mem']}, machine CPU sum {msum:.3f}, pods' CPU sum {mc:.3f}" + ("; " + "; ".join(bad) if bad else "; agree within 10 %"))
sys.exit(1 if bad else 0)
PY
	verdict COR-127 "$ok" "$(cat "$WORK/metrics.agree")"
	# a custom metric pushed with value 42
	local tpush
	tpush=$(now_ms)
	sdk_host 'import os
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    c.apps.metrics_push("burn", "queue_depth", 42.0)' >>"$LOG"
	ok=0
	for i in $(seq 1 30); do
		json=$(metrics_json)
		python3 -c 'import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d["apps"]["burn"].get("custom", {}).get("queue_depth") == 42.0 else 1)' "$json" && { ok=1; break; }
		sleep 1
	done
	verdict COR-127 "$ok" "a custom metric pushed with value 42 appears in apps.metrics within 30 s: $(($(now_ms) - tpush)) ms"
	# redeploy burn with scale 0: entries disappear within 60 s
	python3 "$HERE/mkapp.py" burn --image busybox:stable --scale 0 --cpu 0.5 --mem 320 --health / --cmd "$spec" | on_m1 b2-burn0.json
	deploy_file b2-burn0.json >>"$LOG" 2>&1
	t0=$(now_ms)
	ok=0
	for i in $(seq 1 60); do
		json=$(metrics_json)
		python3 -c 'import json,sys; d=json.loads(sys.argv[1]); a=d["apps"]["burn"]; sys.exit(0 if not d["pods"]["burn"] and not (a.get("cpu") or 0) > 0.01 else 1)' "$json" && { ok=1; break; }
		sleep 1
	done
	verdict COR-127 "$ok" "after burn is redeployed with scale 0 its pods are absent and its usage reads zero within 60 s: $(($(now_ms) - t0)) ms"
	nca_on m1 app remove burn >>"$LOG" 2>&1
	nca_on m1 app remove idle >>"$LOG" 2>&1
	return 0
}

# ── main ────────────────────────────────────────────────────────────────────────────────────

main() {
	local t_start
	t_start=$(date +%s)
	if [ "$MODE" = --attach ]; then
		events_start
		[ -s "$KEY_FILE" ] || { echo "no $KEY_FILE: --attach needs the work directory of the run that started the machines" >&2; exit 2; }
	else
		setup_machines || { fail SETUP "the machines could not be started and enrolled"; echo "DONE $BLK_FAIL failed"; return 1; }
	fi
	blk INIT "" step_init
	blk LIFE "" step_life
	blk SIGNALS "" step_signals
	blk ROLL "" step_roll
	blk LOGS "" step_logs
	blk ROUTES "" step_routes
	blk NETWORK "" step_network
	blk PROBES "" step_probes
	blk BACKUP "" step_backup
	blk RESTORE "" step_restore
	blk VOLUMES "" step_volumes
	blk MISC "" step_misc
	blk METRICS "" step_metrics
	blk STATUS "" step_status
	blk STRESS "" step_stress
	echo "DONE $BLK_FAIL failed, $((($(date +%s) - t_start) / 60)) min, log $LOG"
	return "$BLK_FAIL"
}
main
