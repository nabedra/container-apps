#!/usr/bin/env bash
# Live checks of the beta-blocker records that only real machines can show (docs/testing/BETA-BLOCKERS.md,
# decisions 51 and 52). Five privileged Debian containers on the local Docker, each with systemd, its
# own Docker Engine and `nca daemon` (scripts/live/lib.sh). One verdict line per criterion:
#
#   PASS <record id> <criterion and what was seen>
#   FAIL <record id> <what was seen>
#   NOTE <record id> <what this run does not show>
#
# Exit status is the number of FAIL lines. A step never prints PASS without checking: every PASS comes
# from a comparison made in this script. Diagnostics: target/live/blockers/blockers.log.
#
#   scripts/live/blockers.sh              install the five machines and run every step
#   scripts/live/blockers.sh --attach     run on the machines of an earlier LIVE_KEEP=1 run (BLK_ONLY picks steps)
#
# The machines and their roles (COO-012 asks for two worker joins, then two controller joins):
#   m1 `nca init`; m2 worker; m3 worker --ingress; m4 controller; m5 controller (three voters after m5).
#
# Steps (run in this order; BLK_ONLY="EDGE-001 RES-004" runs only those, prerequisites taken as met):
#   EDGE-001  a cluster of one machine does everything alone                         (m1 only)
#   COO-012   voter counts 1,1,1,1,3 while joining 2 workers then 2 controllers (COR-125 is checked after
#             each stage too)
#   COR-010   each joined machine listed active with the address, architecture and daemon version it
#             reports, ingress true on m3 only; COR-011: three voters, a leader, a deploy through each
#             controller's own endpoint with a rising revision
#   SEC-005   no signer or decrypt key sentinel on a worker, before and after a restart
#   SEQ       COR-067 (unlabelled containers untouched through deploy, scale, update, restart, stop,
#             start, remove, drain of m2, leave of m3, stop and start of the daemon on m4) and
#             COR-125 (`nca status` against the full lists after every operation), one sequence
#   RES-004   what `leave` and `uninstall --purge` leave on m3 and on the machines that stay; join again
#
# Environment: NCA_BIN (default daemon/target/release/nca, a prebuilt release binary; this script does not
# build), LIVE_KEEP=1 (leave the machines up), LIVE_PREFIX (default nca-blk), LIVE_SUBNET_PREFIX (default
# 172.31.249, apart from run.sh 172.31.250 and the SDK review 172.31.252), LIVE_CPUS, LIVE_MEMORY (2g).
# Not shown here and left to the other live scripts or the in-process suite: see notes/coverage/u7-demo-path.md.
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
LIVE_PREFIX=${LIVE_PREFIX:-nca-blk}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.249}
LIVE_MEMORY=${LIVE_MEMORY:-2g}
WORK=$ROOT/target/live/blockers
LOG=$WORK/blockers.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
mkdir -p "$WORK"
if [ "$MODE" != --attach ]; then : >"$LOG"; fi
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
MACHINES=(m1 m2 m3 m4 m5)
CONTROLLERS="m1 m4 m5"
MIB=1048576

BLK_FAIL=0
BLK_SEEN=0
declare -A BLK_OK=()

cleanup() {
	jobs -p | xargs -r kill 2>/dev/null
	stop_listeners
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

# blk ID NEEDS FUNCTION: run a step; a step that fails a prerequisite or prints no verdict is a FAIL.
# BLK_ONLY lists the ids to run (prerequisites are then taken as met).
blk() {
	local id=$1 needs=$2 fn=$3 r before
	if [ -n "${BLK_ONLY:-}" ]; then
		case " $BLK_ONLY " in *" $id "*) needs="" ;; *) return ;; esac
	fi
	for r in $needs; do
		if [ -z "${BLK_OK[$r]:-}" ]; then
			fail "$id" "not run: step $r did not finish"
			return
		fi
	done
	log "--- step $id"
	before=$BLK_SEEN
	if "$fn"; then BLK_OK[$id]=1; fi
	if [ "$BLK_SEEN" = "$before" ]; then fail "$id" "the step printed no verdict"; fi
}

# ── helpers (run.sh is not sourceable; these are the parts of it these steps use) ──────────────

on_m1() { mx m1 sh -c "cat > /tmp/$1"; }

# nca_q ARGS...: the CLI on a controller that answers (m1 first).
nca_q() {
	local m
	for m in $CONTROLLERS; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
app_stopped() { nca_q app status "$1" | python3 "$HERE/lj.py" app-stopped; }
machines_ready() { nca_q machines | python3 "$HERE/lj.py" machines-ready "$1"; }
machine_id_of() { nca_q machines | python3 "$HERE/lj.py" machine-id "$(ip_of "$1"):7400"; }
voters() { nca_q cluster status | python3 "$HERE/lj.py" len voter_ids; }
voters_are() { [ "$(voters)" = "$1" ]; }

# pods_on_id MACHINE_ID: the number of pods of all apps that the machine runs.
pods_on_id() {
	local app n=0 c
	for app in $(nca_q apps | python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))'); do
		c=$(nca_q app pods "$app" | python3 -c 'import json,sys; print(sum(1 for p in json.load(sys.stdin)["items"] if p["machine_id"]==sys.argv[1]))' "$1") || c=0
		n=$((n + c))
	done
	echo "$n"
}

# join_blk M ROLE [JOIN FLAGS...]: invite on m1, join M (always through m1).
join_blk() {
	local m=$1 role=$2 out join t0
	shift 2
	out=$(nca_on m1 machine invite --role "$role") || { log "invite --role $role failed"; return 1; }
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || { log "no value in the invite output"; return 1; }
	t0=$(now_ms)
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG" || { log "join $m ($role) failed"; return 1; }
	timing "join-$m-$role" "$t0"
}

# mkapp_to_m1 FILE ID MKAPP-FLAGS...: the app or cron JSON on m1 as /tmp/FILE.
mkapp_to_m1() {
	local file=$1
	shift
	python3 "$HERE/mkapp.py" "$@" | on_m1 "$file"
}

WEBCMD='mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www'

# timed_ok ID LABEL MAX_MS CMD...: CMD must succeed, not say "unavailable" and finish within MAX_MS
# (the time includes the docker exec into the machine). Its output is left in $WORK/last.out.
timed_ok() {
	local id=$1 label=$2 max=$3 t0 ms rc
	shift 3
	t0=$(now_ms)
	"$@" >"$WORK/last.out" 2>>"$LOG"
	rc=$?
	ms=$(($(now_ms) - t0))
	if [ "$rc" -ne 0 ]; then
		fail "$id" "$label: exit $rc after ${ms} ms: $(head -c 200 "$WORK/last.out")"
		return 1
	fi
	if grep -qi unavailable "$WORK/last.out"; then
		fail "$id" "$label answered unavailable: $(head -c 200 "$WORK/last.out")"
		return 1
	fi
	if [ "$ms" -gt "$max" ]; then
		fail "$id" "$label took ${ms} ms (limit $max ms)"
		return 1
	fi
	pass "$id" "$label: success in ${ms} ms"
}

# ── setup ───────────────────────────────────────────────────────────────────────────────────

setup_machines() {
	local m
	[ -x "$NCA_BIN" ] || { log "NCA_BIN=$NCA_BIN is not an executable (this script does not build)"; return 1; }
	teardown
	build_machine_image || { log "docker build of Dockerfile.machine failed"; return 1; }
	pull_and_save_images || { log "pulling the images failed"; return 1; }
	start_machines || { log "docker run of the machines failed"; return 1; }
	prepare_machines || { log "inner Docker did not come up or the image load failed"; return 1; }
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || { log "nca install on $m failed"; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { log "no /run/nca/nca.sock on $m"; return 1; }
	done
}

# ── EDGE-001: a cluster of one machine ──────────────────────────────────────────────────────

one_voter() { # LABEL: `nca cluster status` lists exactly the one voter and a quorum
	local s n q
	s=$(nca_on m1 cluster status) || { fail EDGE-001 "$1: cluster status failed"; return 1; }
	n=$(printf '%s' "$s" | python3 "$HERE/lj.py" len voter_ids)
	q=$(printf '%s' "$s" | python3 "$HERE/lj.py" get quorum_available)
	if [ "$n" = 1 ] && { [ "$q" = True ] || [ "$q" = true ]; }; then return 0; fi
	fail EDGE-001 "$1: voter_ids has $n entries, quorum_available $q"
	return 1
}

edge_deploy() { nca_on m1 app deploy -f "/tmp/$1"; }
edge_secret() { printf 'blk-secret-value' | nca_on m1 secret set blk-secret --value-stdin; }
edge_trigger() { nca_on m1 cron trigger job; }
edge_backup() { nca_on m1 cluster backup -o /tmp/blk-backup.db; }

step_edge001() {
	local ok=1 t_cron run peak=0 n samples=0 steady=0 started sched late gen0 gen1
	(umask 077 && MX_TIMEOUT=180 nca_on m1 init --name blk --advertise "$(ip_of m1):7400" >"$WORK/init.json") ||
		{ fail EDGE-001 "nca init failed"; return 1; }
	one_voter "after init" || return 1
	# the scheduled cron first: its first minute passes while the rest runs
	mkapp_to_m1 blk-tick.json tick --cron --schedule 1m --cmd 'echo tick-ran' || { fail EDGE-001 "mkapp tick failed"; return 1; }
	t_cron=$(now_ms)
	timed_ok EDGE-001 "scheduled cron deploy" 2000 nca_on m1 cron deploy -f /tmp/blk-tick.json || ok=0

	mkapp_to_m1 blk-web.json web --health / --route web.blk.test --cpu 0.05 --mem 32 --cmd "$WEBCMD" || { fail EDGE-001 "mkapp web failed"; return 1; }
	timed_ok EDGE-001 "apps.deploy with a health path and a route" 2000 edge_deploy blk-web.json || ok=0
	wait_until 120 "web ready" app_ready web 1 && pass EDGE-001 "web is ready within 120 s" || { fail EDGE-001 "web not ready in 120 s"; ok=0; }
	mkapp_to_m1 blk-web.json web --health / --route web.blk.test --cpu 0.05 --mem 32 --scale 2 --cmd "$WEBCMD" || { fail EDGE-001 "mkapp web x2 failed"; return 1; }
	timed_ok EDGE-001 "redeploy with a larger scale" 2000 edge_deploy blk-web.json || ok=0
	wait_until 120 "web x2 ready" app_ready web 2 && pass EDGE-001 "web has 2 ready pods within 120 s" || { fail EDGE-001 "web not at 2 ready pods in 120 s"; ok=0; }

	mkapp_to_m1 blk-web.json web --health / --route web.blk.test --cpu 0.05 --mem 32 --scale 2 --env VER=2 --cmd "$WEBCMD" || { fail EDGE-001 "mkapp web update failed"; return 1; }
	gen0=$(nca_on m1 app status web | python3 "$HERE/lj.py" get generation)
	timed_ok EDGE-001 "rolling update" 2000 edge_deploy blk-web.json || ok=0
	started=$SECONDS
	while [ $((SECONDS - started)) -lt 150 ]; do
		n=$(nca_on m1 app pods web | python3 "$HERE/lj.py" count) || n=0
		[ "$n" -le "$peak" ] || peak=$n
		samples=$((samples + 1))
		if [ $((SECONDS - started)) -ge 25 ] && app_ready web 2; then steady=$((steady + 1)); else steady=0; fi
		[ "$steady" -ge 3 ] && break
		sleep 1
	done
	if [ "$steady" -lt 3 ]; then
		fail EDGE-001 "the rolling update did not settle in 150 s"
		ok=0
	elif gen1=$(nca_on m1 app status web | python3 "$HERE/lj.py" get generation) && [ "$gen1" -le "$gen0" ] 2>/dev/null; then
		fail EDGE-001 "the env change did not start a new generation (generation $gen0 -> $gen1): there was no rolling update to bound"
		ok=0
	elif [ "$peak" -le 3 ] && [ "$peak" -ge 2 ]; then
		pass EDGE-001 "the rolling update (generation $gen0 -> $gen1) never held more than one surge pod (peak $peak pods of web in $samples samples)"
	else
		fail EDGE-001 "peak pods of web during the rolling update: $peak (expected 2 or 3)"
		ok=0
	fi

	timed_ok EDGE-001 "secrets.set" 2000 edge_secret || ok=0
	mkapp_to_m1 blk-vol.json vol --health / --cpu 0.05 --mem 32 --volume "/data:data:persistent:64" \
		--cmd 'mkdir -p /data /www; date > /data/f; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' || { fail EDGE-001 "mkapp vol failed"; return 1; }
	timed_ok EDGE-001 "deploy of an app with a local persistent volume" 2000 edge_deploy blk-vol.json || ok=0
	wait_until 120 "vol ready" app_ready vol 1 && pass EDGE-001 "the volume app is ready within 120 s" || { fail EDGE-001 "vol not ready in 120 s"; ok=0; }

	mkapp_to_m1 blk-job.json job --cron --cmd 'echo job-ran' || { fail EDGE-001 "mkapp job failed"; return 1; }
	nca_on m1 cron deploy -f /tmp/blk-job.json >>"$LOG" 2>&1 || { fail EDGE-001 "cron deploy of job failed"; ok=0; }
	if timed_ok EDGE-001 "crons.runs.trigger" 2000 edge_trigger; then
		run=$(python3 "$HERE/lj.py" get id <"$WORK/last.out")
		if wait_until 120 "run $run succeeded" sh -c "[ \"\$(docker exec $(ctr m1) nca --json cron run get $run | python3 $HERE/lj.py get state)\" = succeeded ]"; then
			pass EDGE-001 "the triggered run $run ended succeeded"
		else
			fail EDGE-001 "the triggered run $run did not succeed in 120 s"
			ok=0
		fi
	else
		ok=0
	fi
	if timed_ok EDGE-001 "nca cluster backup" 2000 edge_backup; then
		if [ "$(mx m1 head -c 15 /tmp/blk-backup.db)" = "SQLite format 3" ]; then
			pass EDGE-001 "the backup wrote a SQLite file"
		else
			fail EDGE-001 "the backup file is not an SQLite file"
			ok=0
		fi
	else
		ok=0
	fi

	if wait_until 150 "a scheduled run" sh -c "[ \"\$(docker exec $(ctr m1) nca --json cron runs tick | python3 $HERE/lj.py count)\" -ge 1 ]"; then
		# its time: the first minute boundary after the deploy (the schedule is "every 1m"); the run record
		# must exist within 60 s of it (the run's own created_at is the evidence, not the time we looked)
		sched=$(nca_on m1 cron runs tick | python3 -c '
import json, sys
t_deploy = int(sys.argv[1])
first = (t_deploy // 60000 + 1) * 60000
runs = sorted(json.load(sys.stdin)["items"], key=lambda r: r["created_at"])
r = runs[0]
print("%d %d %s" % (r["created_at"] - first, r["created_at"] - t_deploy, r["state"]))' "$t_cron")
		late=${sched%% *}
		if [ "$late" -le 60000 ] 2>/dev/null; then
			pass EDGE-001 "the 1m scheduled cron's first run record was created ${late} ms after the first minute boundary after its deploy (limit 60000 ms; ms after deploy and state: ${sched#* })"
		else
			fail EDGE-001 "the 1m scheduled cron's first run was created '${late}' ms after its time (limit 60000 ms): $sched"
			ok=0
		fi
	else
		fail EDGE-001 "the 1m scheduled cron recorded no run in 150 s"
		ok=0
	fi
	one_voter "at the end" || ok=0
	[ "$ok" = 1 ] && pass EDGE-001 "voter_ids listed 1 voter after init and after the writes"
	note EDGE-001 "not checked here: a cluster webhook delivery (in process: v2 tests) and the negative control (a build that needs two acknowledgements; in process: the same writes answer unavailable without a quorum)"
	# leave the cluster as the next step expects it: the crons, apps and secret removed
	nca_on m1 cron remove tick >>"$LOG" 2>&1
	nca_on m1 cron remove job >>"$LOG" 2>&1
	nca_on m1 app remove web >>"$LOG" 2>&1
	nca_on m1 app remove vol >>"$LOG" 2>&1
	nca_on m1 secret remove blk-secret >>"$LOG" 2>&1
	return 0
}

# ── network snapshots (COO-012 joins record them for RES-004) ───────────────────────────────

# net_lines M: the lines of M's routes, neighbours, links, bridge table, firewall and rules that name the
# product's devices or the pod range, state words and counters removed, sorted.
net_lines() {
	mx "$1" sh -c '
		ip -o route 2>/dev/null
		ip -o neigh 2>/dev/null
		ip -br link 2>/dev/null
		bridge fdb show 2>/dev/null
		nft list ruleset 2>/dev/null
		ip rule 2>/dev/null
	' | grep -E 'wg|nca|100\.64\.|br-' |
		sed -E 's/ (REACHABLE|STALE|DELAY|PROBE|PERMANENT|FAILED|INCOMPLETE|NOARP)$//; s/ (packets|bytes) [0-9]+//g' | sort -u
}

# residue M: what of the product's host state is on M, one "kind: text" per line.
residue() {
	mx "$1" sh -c '
		docker ps -a --format "{{.Names}} {{.Image}} {{.Labels}}" 2>/dev/null | grep -iE "nca|caddy" | sed "s/^/container: /"
		docker network ls --format "{{.Name}}" 2>/dev/null | grep -x nca | sed "s/^/network: /"
		nft list tables 2>/dev/null | grep -i nca | sed "s/^/nft: /"
		ip -br link 2>/dev/null | grep -E "^(nca|wg|vx|br-)" | sed "s/^/link: /"
		ip -o route 2>/dev/null | grep -E "wg|nca|100\.64\." | sed "s/^/route: /"
		ip -o neigh 2>/dev/null | grep -E "wg|nca|100\.64\." | sed "s/^/neighbour: /"
		bridge fdb show 2>/dev/null | grep -E "wg|nca|br-" | sed "s/^/fdb: /"
		ls -d /var/lib/nca /etc/nca /run/nca /etc/systemd/system/nca.service 2>/dev/null | sed "s/^/path: /"
		systemctl is-active nca 2>/dev/null | grep -x active | sed "s/^/unit: /"
	'
}

# ── COO-012: voter counts while joining ─────────────────────────────────────────────────────

stage_voters() { # LABEL EXPECTED: the count holds over 6 s (and, for 3, is reached within 60 s)
	local want=$2 i n
	if [ "$want" = 3 ]; then
		wait_until 60 "three voters" voters_are 3 || { fail COO-012 "$1: voters are $(voters), expected 3 within 60 s"; return 1; }
	fi
	for i in 1 2 3; do
		n=$(voters)
		[ "$n" = "$want" ] || { fail COO-012 "$1: voters are $n, expected $want"; return 1; }
		sleep 2
	done
	pass COO-012 "$1: $want voter(s) for 6 s"
}

role_of() { mx "$1" nca --json status 2>/dev/null | python3 "$HERE/lj.py" path local.role; }

step_joins() {
	local m r ok=1
	stage_voters "after init (m1)" 1 || ok=0
	check125 "init" || ok=0
	join_blk m2 worker || { fail COO-012 "join m2 (worker) failed"; return 1; }
	wait_until 120 "2 machines active" machines_ready 2 || { fail COO-012 "m2 not active"; return 1; }
	stage_voters "after the worker m2" 1 || ok=0
	check125 "the join of the worker m2" || ok=0
	for m in m1 m2; do net_lines "$m" >"$WORK/net-base-$m.txt"; done
	join_blk m3 worker --ingress || { fail COO-012 "join m3 (worker, ingress) failed"; return 1; }
	wait_until 120 "3 machines active" machines_ready 3 || { fail COO-012 "m3 not active"; return 1; }
	sleep 8
	# (the lines for m3's block appear on the other machines once pods run there: the delta is taken in step SEQ, after s3 is placed)
	stage_voters "after the worker m3" 1 || ok=0
	check125 "the join of the worker m3" || ok=0
	join_blk m4 controller || { fail COO-012 "join m4 (controller) failed"; return 1; }
	wait_until 120 "4 machines active" machines_ready 4 || { fail COO-012 "m4 not active"; return 1; }
	stage_voters "after the first controller join (m4, two controllers)" 1 || ok=0
	check125 "the join of the controller m4" || ok=0
	join_blk m5 controller || { fail COO-012 "join m5 (controller) failed"; return 1; }
	wait_until 120 "5 machines active" machines_ready 5 || { fail COO-012 "m5 not active"; return 1; }
	stage_voters "after the second controller join (m5, three controllers)" 3 || ok=0
	check125 "the join of the controller m5" || ok=0
	for m in m2 m3; do
		r=$(role_of "$m")
		if [ "$r" = member ]; then pass COO-012 "worker $m reports role member"; else fail COO-012 "worker $m reports role '$r'"; ok=0; fi
	done
	for m in m1 m4 m5; do
		r=$(role_of "$m")
		if [ "$r" = voter ]; then pass COO-012 "controller $m reports role voter"; else fail COO-012 "controller $m reports role '$r' (three voters expected)"; ok=0; fi
	done
	note COO-012 "not checked here: 12 machines, 100 seeds, replacement of a voter by a standby (in process: coo012_voter_set_is_bounded_and_no_worker_is_admitted, 2 seeds on 9 machines)"
	return 0
}

# ── COR-010 and COR-011: what the joins above produced ──────────────────────────────────────

# arch_of M: Machine.architecture as the machine itself reports it (uname -m).
arch_of() {
	local a
	a=$(mx "$1" uname -m </dev/null)
	case $a in
	x86_64) echo amd64 ;;
	aarch64) echo arm64 ;;
	*) echo "$a" ;;
	esac
}

step_enrolment() {
	local m id j want_ing own_ver mism ok=1 want got leader prev rev apps="" a addr arch
	for m in m2 m3 m4 m5; do
		id=$(machine_id_of "$m") || { fail COR-010 "$m is not listed"; ok=0; continue; }
		j=$(nca_q machine get "$id") || { fail COR-010 "machine get $id ($m) failed"; ok=0; continue; }
		want_ing=false
		[ "$m" != m3 ] || want_ing=true
		own_ver=$(mx "$m" nca --json status | python3 "$HERE/lj.py" path local.version)
		addr=$(ip_of "$m"):7400
		arch=$(arch_of "$m")
		mism=$(printf '%s' "$j" | python3 -c '
import json, sys
try:
    m = json.load(sys.stdin)
except Exception as e:
    print("the machine record is not readable JSON: %s" % e)
    sys.exit(0)
want = {"status": "active", "address": sys.argv[1], "architecture": sys.argv[2], "daemon_version": sys.argv[3], "ingress": sys.argv[4] == "true"}
print("; ".join(f"{k}={m.get(k)!r} (want {v!r})" for k, v in want.items() if m.get(k) != v))
' "$addr" "$arch" "$own_ver" "$want_ing")
		[ -n "$own_ver" ] || mism="the machine's own status gave no daemon version"
		if [ -z "$mism" ]; then
			pass COR-010 "$m ($id): active, address $(ip_of "$m"):7400, architecture $(arch_of "$m") (uname), daemon_version $own_ver (its own status), ingress $want_ing"
		else
			fail COR-010 "$m ($id) differs from what the machine reports: $mism"
			ok=0
		fi
	done
	note COR-010 "not checked here: a join through a plain member (a worker cannot be the peer in 1.1.0, decision 49), the full-machine precondition and the pod placed on the new machine within 60 s, 20 seeds"

	# COR-011: m1, m4 and m5 are the three controllers
	want=$(for m in m1 m4 m5; do machine_id_of "$m"; done | sort | tr '\n' ' ')
	got=$(nca_q cluster status | python3 -c 'import json,sys; print(" ".join(sorted(json.load(sys.stdin)["voter_ids"])), end=" ")')
	leader=$(nca_q cluster status | python3 "$HERE/lj.py" get leader_id)
	if [ "$want" = "$got" ] && [ -n "$leader" ] && [ "$leader" != None ] && [ "$leader" != null ]; then
		pass COR-011 "cluster status lists exactly the three controllers as voters ($got) and names leader $leader"
	else
		fail COR-011 "voter_ids [$got], expected [$want]; leader '$leader'"
		ok=0
	fi
	prev=$(nca_q cluster status | python3 "$HERE/lj.py" get revision)
	for m in m5 m1 m4; do
		python3 "$HERE/mkapp.py" "c011-$m" --health / --cpu 0.05 --mem 32 --cmd "$WEBCMD" | mx "$m" sh -c "cat > /tmp/blk-c011.json" ||
			{ fail COR-011 "could not write the app file on $m"; ok=0; continue; }
		nca_on "$m" app deploy -f /tmp/blk-c011.json >"$WORK/last.json" 2>>"$LOG" || { fail COR-011 "deploy through $m failed"; ok=0; continue; }
		rev=$(last_rev)
		if [ -n "$rev" ] && [ "$rev" -gt "$prev" ] 2>/dev/null; then
			pass COR-011 "deploy through $m committed revision $rev, above $prev"
			prev=$rev
		else
			fail COR-011 "deploy through $m returned revision '$rev', not above $prev"
			ok=0
		fi
		apps="$apps c011-$m"
	done
	for a in $apps; do
		wait_until 120 "$a ready" app_ready "$a" 1 || { fail COR-011 "$a is not ready in 120 s"; ok=0; }
		nca_on m1 app remove "$a" >>"$LOG" 2>&1
	done
	note COR-011 "not checked here: 50 seeds in a simulated cluster (in process: 3 seeds) and the 30 s bound from the second join (the join of m5 is followed by a 60 s wait in COO-012)"
	return 0
}

# ── SEC-005: key sentinels on a worker ──────────────────────────────────────────────────────

make_needles() { # writes $WORK/needles.json from the identity table of a controller's local.db
	rm -f "$WORK"/m1-local.db*
	docker cp "$(ctr m1):/var/lib/nca/local.db" "$WORK/m1-local.db" >>"$LOG" 2>&1 || return 1
	docker cp "$(ctr m1):/var/lib/nca/local.db-wal" "$WORK/m1-local.db-wal" >>"$LOG" 2>&1 || true
	docker cp "$(ctr m1):/var/lib/nca/local.db-shm" "$WORK/m1-local.db-shm" >>"$LOG" 2>&1 || true
	python3 - "$WORK" <<'PY'
import base64, json, sqlite3, sys
work = sys.argv[1]
c = sqlite3.connect(f"{work}/m1-local.db")
rows = dict(c.execute("select key, value from identity where key in ('ca.key','worker_ca.key','data_key')").fetchall())
needles = []
for key in ("ca.key", "worker_ca.key", "data_key"):
    value = rows.get(key)
    if value is None:
        print(f"missing {key}", file=sys.stderr)
        sys.exit(1)
    if isinstance(value, str):
        value = value.encode()
    needles.append([key, value.hex()])
    needles.append([key + " (base64)", base64.b64encode(value).hex()])
    needles.append([key + " (hex)", value.hex().encode().hex()])
    # the first two body lines of a PEM private key hold the private scalar; the later lines of an EC
    # key repeat the public point, which the public certificates carry too (a false positive)
    body = [l for l in value.decode("latin-1").splitlines() if not l.startswith("-----")]
    for line in body[:2]:
        if len(line) >= 32:
            needles.append([key + " (pem line)", line.encode("latin-1").hex()])
json.dump(needles, open(f"{work}/needles.json", "w"))
print(len(needles), "needles for", sorted(rows))
PY
}

# scan_machine M: "LABEL PATH" for each sentinel found in M's daemon directories and its journal.
scan_machine() {
	mx "$1" journalctl -u nca --no-pager >"$WORK/journal-$1.txt" 2>>"$LOG" </dev/null || true
	{ MX_TIMEOUT=300 mx "$1" tar -cf - /var/lib/nca /etc/nca 2>>"$LOG" </dev/null || true; } |
		python3 "$HERE/scan_keys.py" "$WORK/needles.json" "$WORK/journal-$1.txt"
}

step_sec005() {
	local found m kind ok=1
	make_needles >>"$LOG" 2>&1 || { fail SEC-005 "could not read the signer and decrypt keys from m1's local.db"; return 1; }
	# positive control: the scan finds all three kinds on a controller
	found=$(scan_machine m4) || { fail SEC-005 "scan of the controller m4 failed"; return 1; }
	for kind in ca.key worker_ca.key data_key; do
		if ! printf '%s\n' "$found" | grep -q "^$kind "; then
			fail SEC-005 "control: the scan of the controller m4 does not find $kind: the scan cannot see it"
			return 1
		fi
	done
	pass SEC-005 "control: the scan finds the cluster CA key, the worker CA key and the data key on the controller m4"
	for m in m2 m3; do
		found=$(scan_machine "$m") || { fail SEC-005 "scan of $m failed"; ok=0; continue; }
		if [ -n "$found" ]; then fail SEC-005 "worker $m holds key material: $(printf '%s' "$found" | tr '\n' ';' | cut -c1-300)"; ok=0; else pass SEC-005 "worker $m: 0 sentinel matches in /var/lib/nca, /etc/nca and its journal"; fi
	done
	for m in m2 m3; do
		mx "$m" systemctl restart nca >>"$LOG" 2>&1 || { fail SEC-005 "restart of nca on $m failed"; ok=0; continue; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock
		wait_until 60 "status on $m" mx "$m" nca --json status
		found=$(scan_machine "$m") || { fail SEC-005 "rescan of $m failed"; ok=0; continue; }
		if [ -n "$found" ]; then fail SEC-005 "worker $m holds key material after a restart: $(printf '%s' "$found" | tr '\n' ';' | cut -c1-300)"; ok=0; else pass SEC-005 "worker $m after a restart: 0 sentinel matches"; fi
	done
	note SEC-005 "not checked here: the join transcript and a lost reply (in process: sec005_a_worker_never_holds_the_cluster_signing_or_decryption_keys scans the join answers and a retry); the key provenance review of the production join path"
	return 0
}

# ── SEQ: COR-067 and COR-125 over one sequence ──────────────────────────────────────────────

UNLABELLED="blk-run blk-always blk-exited"
LISTENER_PIDS=()

# snap_unlabelled M: "name id status started finished restarts" of the three unlabelled containers.
snap_unlabelled() {
	local c
	for c in $UNLABELLED; do
		mx "$1" docker inspect -f '{{.Name}} {{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.State.FinishedAt}} {{.RestartCount}}' "$c" 2>&1
	done
}

start_unlabelled() { # three containers per machine, then an events listener on each
	local m
	for m in "${MACHINES[@]}"; do
		mx "$m" docker run -d --name blk-run busybox:stable sleep 1000000 >>"$LOG" 2>&1 || return 1
		mx "$m" docker run -d --restart always --name blk-always busybox:stable sleep 1000000 >>"$LOG" 2>&1 || return 1
		mx "$m" docker run --name blk-exited busybox:stable true >>"$LOG" 2>&1 || return 1
		snap_unlabelled "$m" >"$WORK/unl-before-$m.txt"
		[ "$(grep -c . "$WORK/unl-before-$m.txt")" = 3 ] || return 1
		grep -q ' running ' "$WORK/unl-before-$m.txt" && grep -q ' exited ' "$WORK/unl-before-$m.txt" || return 1
	done
	sleep 2
	for m in "${MACHINES[@]}"; do
		: >"$WORK/unl-events-$m.txt"
		(timeout 7200 docker exec "$(ctr "$m")" docker events \
			--filter container=blk-run --filter container=blk-always --filter container=blk-exited \
			--format '{{.Time}} {{.Type}} {{.Action}} {{.Actor.Attributes.name}}' >>"$WORK/unl-events-$m.txt" 2>>"$LOG") &
		LISTENER_PIDS+=($!)
	done
	sleep 2
}

# stop_listeners: end the `docker events` listeners (the subshells and the docker exec clients).
stop_listeners() {
	local p
	for p in "${LISTENER_PIDS[@]:-}"; do
		if [ -n "$p" ]; then kill "$p" 2>/dev/null; fi
	done
	LISTENER_PIDS=()
	pkill -f "docker events --filter container=blk-run" 2>/dev/null
	return 0
}

# status_matches REV PODS: no output when `nca status` of every running controller agrees with the full
# lists; else one problem per line.
status_matches() {
	local rev=$1 c ctrls="" apps n=0 app
	rm -f "$WORK"/st-*.json
	for c in $CONTROLLERS; do
		if machine_running "$c" && mx "$c" nca --json status >"$WORK/st-$c.json" 2>>"$LOG"; then ctrls="$ctrls $c"; else rm -f "$WORK/st-$c.json"; fi
	done
	nca_q machines >"$WORK/machines.json" 2>>"$LOG" || { echo "machines list failed"; return 0; }
	nca_q apps >"$WORK/apps.json" 2>>"$LOG" || { echo "apps list failed"; return 0; }
	apps=$(python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(open(sys.argv[1]))["items"]))' "$WORK/apps.json")
	for app in $apps; do
		c=$(nca_q app pods "$app" | python3 "$HERE/lj.py" count) || { echo "pods of $app: list failed"; return 0; }
		n=$((n + c))
	done
	python3 - "$WORK" "$rev" "${ctrls# }" "$n" <<'PY'
import json, sys
work, want_rev, ctrls, npods = sys.argv[1], sys.argv[2], sys.argv[3].split(), int(sys.argv[4])
def load(name):
    try:
        return json.load(open(f"{work}/{name}"))
    except Exception:
        return None
bad = []
nm = len((load("machines.json") or {}).get("items", []))
na = len((load("apps.json") or {}).get("items", []))
voters, leaders, clusters = [], [], {}
for c in ctrls:
    st = load(f"st-{c}.json")
    if st and not (st.get("local") or {}).get("initialised"):
        continue  # not enrolled yet
    if not st or not st.get("cluster"):
        bad.append(f"{c}: no cluster block in nca status ({st and st.get('error')})")
        continue
    loc = st["local"]
    if loc.get("role") == "voter":
        voters.append(loc["machine"])
    if loc.get("leader") and loc.get("leader") == loc.get("machine"):
        leaders.append(loc["machine"])
    clusters[c] = st["cluster"]
if len(leaders) != 1:
    bad.append(f"machines naming themselves leader: {leaders}")
for c, cl in clusters.items():
    if sorted(cl.get("voter_ids", [])) != sorted(voters):
        bad.append(f"{c}: voter_ids {cl.get('voter_ids')} but the voters' own status says {voters}")
    if leaders and cl.get("leader_id") != leaders[0]:
        bad.append(f"{c}: leader_id {cl.get('leader_id')} but {leaders[0]} names itself leader")
    if cl.get("quorum_available") is not True:
        bad.append(f"{c}: quorum_available {cl.get('quorum_available')}")
    got = (cl.get("machine_count"), cl.get("app_count"), cl.get("pod_count"))
    if got != (nm, na, npods):
        bad.append(f"{c}: counts {got} against the full lists {(nm, na, npods)}")
    if want_rev and str(cl.get("revision")) != want_rev:
        bad.append(f"{c}: revision {cl.get('revision')} but the newest commit returned {want_rev}")
vals = list(clusters.values())
for cl in vals[1:]:
    if cl != vals[0]:
        bad.append(f"the controllers disagree: {vals[0]} and {cl}")
print("\n".join(bad))
PY
}

COR125_STEPS=0
# check125 LABEL [REVISION]: the status matches the lists within 45 s of the operation.
check125() {
	local label=$1 rev=${2:-} out="" deadline=$((SECONDS + 45))
	while true; do
		out=$(status_matches "$rev")
		[ -z "$out" ] && break
		[ "$SECONDS" -ge "$deadline" ] && break
		sleep 3
	done
	COR125_STEPS=$((COR125_STEPS + 1))
	if [ -z "$out" ]; then
		pass COR-125 "after $label: status equals the full lists, the voters' own status and the controllers agree"
	else
		fail COR-125 "after $label: $(printf '%s' "$out" | tr '\n' ';' | cut -c1-400)"
		return 1
	fi
}

last_rev() {
	python3 "$HERE/lj.py" path revision <"$WORK/last.json" 2>/dev/null ||
		python3 "$HERE/lj.py" path deployment.revision <"$WORK/last.json" 2>/dev/null || true
}

seq_deploy() { # ID SCALE [ENV K=V]
	mkapp_to_m1 "blk-$1.json" "$1" --scale "$2" --health / --cpu 0.05 --mem 32 --cmd "$WEBCMD" ${3:+--env "$3"} || return 1
	MX_TIMEOUT=360 nca_on m1 app deploy -f "/tmp/blk-$1.json" --wait 300s >"$WORK/last.json" 2>>"$LOG"
}

# delta_gone: none of the lines that appeared on m1 and m2 when m3 joined is still there.
delta_gone() {
	local m left
	for m in m1 m2; do
		left=$(net_lines "$m" | comm -12 - "$WORK/net-delta3-$m.txt")
		[ -z "$left" ] || return 1
	done
	return 0
}

step_seq() {
	local ok=1 id2 id3 rev c before after n blk3 m
	check125 "the joins (init, 2 workers, 2 controllers)" || ok=0
	start_unlabelled || { fail COR-067 "could not start the three unlabelled containers on every machine"; return 1; }
	note COR-067 "setup: on each of ${#MACHINES[@]} machines one running, one restart-always and one exited unlabelled container; events listeners started"

	seq_deploy s1 6 || { fail COR-067 "deploy of s1 failed"; return 1; }
	rev=$(last_rev)
	check125 "deploy s1 x6" "$rev" || ok=0
	seq_deploy s1 8 || { fail COR-067 "scale of s1 failed"; return 1; }
	rev=$(last_rev)
	check125 "scale s1 up to 8" "$rev" || ok=0
	seq_deploy s1 3 || { fail COR-067 "scale down of s1 failed"; return 1; }
	rev=$(last_rev)
	check125 "scale s1 down to 3" "$rev" || ok=0
	seq_deploy s1 3 VER=2 || { fail COR-067 "update of s1 failed"; return 1; }
	rev=$(last_rev)
	check125 "rolling update of s1" "$rev" || ok=0
	nca_on m1 app restart s1 >"$WORK/last.json" 2>>"$LOG" || { fail COR-067 "restart of s1 failed"; return 1; }
	wait_until 180 "s1 ready after restart" app_ready s1 3 || { fail COR-067 "s1 not ready after the restart"; return 1; }
	check125 "restart of s1" || ok=0
	nca_on m1 app stop s1 >>"$LOG" 2>&1 || { fail COR-067 "stop of s1 failed"; return 1; }
	wait_until 120 "s1 stopped" app_stopped s1 || { fail COR-067 "s1 did not stop"; return 1; }
	check125 "stop of s1" || ok=0
	nca_on m1 app start s1 >>"$LOG" 2>&1 || { fail COR-067 "start of s1 failed"; return 1; }
	wait_until 180 "s1 ready after start" app_ready s1 3 || { fail COR-067 "s1 not ready after the start"; return 1; }
	check125 "start of s1" || ok=0
	seq_deploy s2 4 || { fail COR-067 "deploy of s2 failed"; return 1; }
	rev=$(last_rev)
	check125 "deploy s2 x4" "$rev" || ok=0
	nca_on m1 app remove s2 >"$WORK/last.json" 2>>"$LOG" || { fail COR-067 "remove of s2 failed"; return 1; }
	rev=$(last_rev)
	check125 "remove of s2" "$rev" || ok=0

	# drain of m2, leave of m3 (its network state is snapshotted first), stop and start of the daemon on m4
	id2=$(machine_id_of m2) || { fail COR-067 "m2 not listed"; return 1; }
	id3=$(machine_id_of m3) || { fail COR-067 "m3 not listed"; return 1; }
	echo "$id3" >"$WORK/m3.id"
	MX_TIMEOUT=420 nca_on m1 machine drain "$id2" --timeout 6m >>"$LOG" 2>&1 || { fail COR-067 "drain of m2 failed"; return 1; }
	check125 "drain of m2" || ok=0
	# some pods on m3 so that its leave moves work; then what m3 shows before the leave (RES-004)
	seq_deploy s3 8 || { fail COR-067 "deploy of s3 failed"; return 1; }
	rev=$(last_rev)
	check125 "deploy s3 x8 after the drain of m2" "$rev" || ok=0
	residue m3 >"$WORK/m3-residue-before.txt"
	pods_on_id "$id3" >"$WORK/m3.pods"
	pods_on_id "$id2" >"$WORK/m2.pods"
	# the lines of m1 and m2 that name m3 (its pod block, its address) now and were not there before it joined
	blk3=$(mx m3 ip -o -4 addr show dev nca0 </dev/null 2>/dev/null | awk '{print $4}' | sed -E 's/^([0-9]+\.[0-9]+\.[0-9]+)\..*/\1./' | head -n 1)
	echo "$blk3" >"$WORK/m3.block"
	for m in m1 m2; do
		net_lines "$m" >"$WORK/net-with3-$m.txt"
		comm -13 "$WORK/net-base-$m.txt" "$WORK/net-with3-$m.txt" | { [ -n "$blk3" ] && grep -F -e "$blk3" -e "$(ip_of m3)" || true; } >"$WORK/net-delta3-$m.txt"
	done
	MX_TIMEOUT=420 mx m3 nca machine leave >>"$LOG" 2>&1 || { fail COR-067 "leave of m3 failed"; return 1; }
	wait_until 120 "m3 gone" sh -c "[ \"\$(docker exec $(ctr m1) nca --json machines | python3 $HERE/lj.py count)\" = 4 ]" || { fail COR-067 "m3 is still listed after its leave"; return 1; }
	# RES-004 reads the routes on the remaining machines within 30 s of the leave
	if wait_until 30 "entries for m3's block gone" delta_gone; then echo ok >"$WORK/m3.delta-gone"; else echo stuck >"$WORK/m3.delta-gone"; fi
	check125 "leave of m3" || ok=0

	MX_TIMEOUT=120 mx m4 nca stop >>"$LOG" 2>&1 || { fail COR-067 "nca stop on m4 failed"; return 1; }
	sleep 5
	MX_TIMEOUT=120 mx m4 nca start >>"$LOG" 2>&1 || { fail COR-067 "nca start on m4 failed"; return 1; }
	wait_until 90 "m4 answers" mx m4 nca --json cluster status || { fail COR-067 "m4 does not answer after nca start"; return 1; }
	wait_until 60 "three voters" voters_are 3
	check125 "stop and start of the daemon on m4" || ok=0
	stop_listeners

	# COR-067: the unlabelled containers are as they were
	for c in "${MACHINES[@]}"; do
		snap_unlabelled "$c" >"$WORK/unl-after-$c.txt"
		before=$(cat "$WORK/unl-before-$c.txt")
		after=$(cat "$WORK/unl-after-$c.txt")
		# a running container's FinishedAt and an exited one's StartedAt do not move either
		if [ "$before" = "$after" ]; then
			pass COR-067 "$c: the 3 unlabelled containers have the same ids, states, start times, finish times and restart counts"
		else
			fail COR-067 "$c: unlabelled containers changed: before [$(printf '%s' "$before" | tr '\n' '|')] after [$(printf '%s' "$after" | tr '\n' '|')]"
			ok=0
		fi
		n=$(grep -c . "$WORK/unl-events-$c.txt")
		if [ "$n" = 0 ]; then
			pass COR-067 "$c: the container runtime's event log has no event for them during the sequence"
		else
			fail COR-067 "$c: $n runtime event(s) for the unlabelled containers: $(head -n 3 "$WORK/unl-events-$c.txt" | tr '\n' '|')"
			ok=0
		fi
	done
	[ "$COR125_STEPS" -ge 10 ] && pass COR-125 "$COR125_STEPS steps checked on every controller (joins, deploy, scale up, scale down, update, restart, stop, start, deploy, remove, drain, leave of a worker, daemon restart)"
	note COR-125 "not checked here: 20 seeds, simulated 5 nodes (in process: cor125_status_equals_committed_state_after_each_of_ten_steps, 1 run) and quorum_available false while no quorum"
	note COR-067 "not checked here: the negative control (a build that removes every unlisted container); the unlabelled containers are not compared after RES-004 purges m3"
	return 0
}

# ── RES-004: what leave and uninstall --purge leave, and joining again ──────────────────────

step_res004() {
	local ok=1 kind line m rest id3 pods new t0
	[ -s "$WORK/m3-residue-before.txt" ] || { fail RES-004 "no snapshot of m3 from before its leave (step SEQ did not reach it)"; return 1; }
	id3=$(cat "$WORK/m3.id")
	# precondition: the snapshot shows each thing the record lists
	for kind in network link nft route container; do
		if ! grep -q "^$kind:" "$WORK/m3-residue-before.txt"; then
			fail RES-004 "precondition: the snapshot of m3 before its leave shows no '$kind' entry ($(wc -l <"$WORK/m3-residue-before.txt") lines), so removal cannot be shown"
			ok=0
		fi
	done
	grep -qi caddy "$WORK/m3-residue-before.txt" || { fail RES-004 "precondition: no ingress proxy (caddy) container on m3 before its leave"; ok=0; }
	pods=$(cat "$WORK/m3.pods")
	[ "$pods" -ge 1 ] 2>/dev/null || { fail RES-004 "precondition: m3 hosted no pod before its leave"; ok=0; }
	for m in m1 m2; do
		# m2 was drained before m3 hosted pods: with no pod there it needs no route to m3's block
		if [ "$m" = m2 ] && [ "$(cat "$WORK/m2.pods" 2>/dev/null)" = 0 ]; then
			note RES-004 "m2 was drained (0 pods) before m3 hosted pods, so no line naming m3 is expected on m2; only m1 shows the precondition and the 30 s removal"
			continue
		fi
		[ -s "$WORK/net-delta3-$m.txt" ] || { fail RES-004 "precondition: no route, neighbour or firewall line naming m3 (block $(cat "$WORK/m3.block" 2>/dev/null)) on $m appeared once m3 hosted pods"; ok=0; }
	done
	[ "$ok" = 1 ] && pass RES-004 "precondition: m3 (ingress worker, $pods pods) showed the bridge network, overlay device, routes, firewall table and ingress proxy; m1 and m2 gained $(cat "$WORK"/net-delta3-m1.txt "$WORK"/net-delta3-m2.txt | wc -l) lines for it"

	if [ "$(cat "$WORK/m3.delta-gone" 2>/dev/null)" = ok ]; then
		pass RES-004 "within 30 s of m3's leave m1 and m2 held none of the lines that appeared when m3 joined"
	else
		fail RES-004 "30 s after m3's leave m1 or m2 still held a line for its block: $(for m in m1 m2; do net_lines "$m" | comm -12 - "$WORK/net-delta3-$m.txt" | head -n 3; done | tr '\n' '|')"
		ok=0
	fi

	t0=$(now_ms)
	MX_TIMEOUT=300 mx m3 nca uninstall --purge >>"$LOG" 2>&1 || { fail RES-004 "uninstall --purge on m3 failed"; return 1; }
	timing uninstall-purge-m3 "$t0"
	rest=$(residue m3 | tr '\n' ';')
	if [ -z "$rest" ]; then
		pass RES-004 "after uninstall --purge m3 has no product container, network, firewall table, link, route, neighbour, directory or unit"
	else
		fail RES-004 "left on m3 after uninstall --purge: $rest"
		ok=0
	fi
	rest=$(mx m3 docker network ls --format '{{.Name}}' 2>&1)
	if printf '%s\n' "$rest" | grep -qx nca; then fail RES-004 "docker network ls on m3 still shows nca"; ok=0; else pass RES-004 "docker network ls on m3 shows no network named nca (it lists: $(printf '%s' "$rest" | tr '\n' ' '))"; fi
	for m in m1 m2; do
		line=$(net_lines "$m" | comm -12 - "$WORK/net-delta3-$m.txt" | head -n 3 | tr '\n' '|')
		[ -z "$line" ] || { fail RES-004 "after the purge $m still holds lines for m3's block: $line"; ok=0; }
	done

	# install again and join with a fresh token: active, and a pod placed on it reaches ready
	mx m3 nca install >>"$LOG" 2>&1 || { fail RES-004 "nca install on m3 after the purge failed"; return 1; }
	wait_until 60 "socket on m3" mx m3 test -S /run/nca/nca.sock || { fail RES-004 "no socket on m3 after reinstall"; return 1; }
	join_blk m3 worker --ingress || { fail RES-004 "m3 could not join again with a fresh token"; return 1; }
	wait_until 120 "m3 active again" machines_ready 4 || { fail RES-004 "m3 did not become active after joining again"; return 1; }
	new=$(machine_id_of m3)
	[ "$new" != "$id3" ] || { fail RES-004 "m3 came back with the old machine id"; ok=0; }
	mkapp_to_m1 blk-res4.json res4 --scale 8 --health / --cpu 0.05 --mem 32 --cmd "$WEBCMD" || return 1
	MX_TIMEOUT=360 nca_on m1 app deploy -f /tmp/blk-res4.json --wait 300s >>"$LOG" 2>&1 || { fail RES-004 "deploy of res4 after the re-enrolment failed"; ok=0; }
	if [ "$(pods_on_id "$new")" -ge 1 ] && app_ready res4 8; then
		pass RES-004 "m3 joined again as $new (a new id), became active, and a ready pod of res4 runs on it"
	else
		fail RES-004 "after joining again no ready pod of res4 is on m3 ($(pods_on_id "$new") pods there)"
		ok=0
	fi
	nca_on m1 app remove res4 >>"$LOG" 2>&1
	note RES-004 "not checked here: a Connection from pods on m1 and m2 to an instance on m3, and the negative control (a build whose uninstall skips network teardown); the precondition check stands in for it: the snapshot is not empty before the purge"
	return 0
}

# ── main ────────────────────────────────────────────────────────────────────────────────────

case $MODE in
full | --attach) ;;
*)
	printf 'unknown mode %s (use --attach)\n' "$MODE" >&2
	exit 2
	;;
esac

if [ "$MODE" != --attach ]; then
	if setup_machines; then
		BLK_OK[setup]=1
	else
		printf 'FAIL SETUP the machines did not come up: see %s\n' "$LOG"
		exit 1
	fi
fi

blk EDGE-001 "" step_edge001
blk COO-012 EDGE-001 step_joins
blk COR-010 COO-012 step_enrolment
blk SEC-005 COO-012 step_sec005
blk SEQ COO-012 step_seq
blk RES-004 SEQ step_res004

printf 'DONE %s failed, log %s\n' "$BLK_FAIL" "$LOG"
exit "$BLK_FAIL"
