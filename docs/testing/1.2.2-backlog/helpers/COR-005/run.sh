#!/usr/bin/env bash
# COR-005 live run. Usage: run.sh main | mut      (from the clone's helpers/COR-005 directory, or by path)
#   main  the release binary ~/nca123/rel/nca-62699a1a: install, init, two joins, deploy, a manual job run, an app whose
#         health path fails once, a webhook, a failing deploy, a backup and the restore of it on a fresh machine,
#         traced for at least 600 s.
#   mut   the negative control: ~/nca123/rel/mut-COR-005 (health-via-python3.patch: every health probe first runs
#         python3), install, init, two joins and the deploy only.
# Needs sudo (bpftrace). Everything with a key or a secret stays in $W/secret (outside the repository, mode 700).
# Cluster: 4 machines of ~/nca123/bin/live on an image without python (Dockerfile.machine-nopy); m1 init, m2 and m3
# join (the cluster of 3), m4 stays fresh for the restore. The client container (python:3.11, SDK) is not a machine.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250} LIVE_CLONE=${LIVE_CLONE:-t8}
G=${1:?main or mut}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LIVE=$HOME/nca123/bin/live
P=$LIVE_PREFIX
SUBNET=$LIVE_SUBNET_PREFIX
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_BASE_IMAGE=nca-bl-cor005-machine:nopy
W=$LIVE_WORK/cor005/$G
case $G in
main) NCA_BIN=$HOME/nca123/rel/nca-62699a1a; MIN_TRACE=${MIN_TRACE:-600} ;;
mut) NCA_BIN=$HOME/nca123/rel/mut-COR-005; MIN_TRACE=0 ;;
*) echo "main or mut" >&2; exit 2 ;;
esac
umask 077
rm -rf "$W"
mkdir -p "$W/out" "$W/secret"
: >"$W/commands.log"
: >"$W/steps.log"
FAILED=0

now() { date +%s.%N; }
mark() { echo "$1 $(now) load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$W/marks"; }
step() { # step NAME rc DETAIL
	local r=PASS
	[ "$2" = 0 ] || { r=FAIL; FAILED=$((FAILED + 1)); }
	printf 'STEP %s %s %s\n' "$1" "$r" "${3:-}" | tee -a "$W/steps.log"
}
# nca M ARGS...: the CLI on machine M (logged by name and arguments; a secret goes through standard input only).
nca() {
	local m=$1
	shift
	echo "$(now) $m $*" >>"$W/commands.log"
	timeout "${NCA_TIMEOUT:-300}" docker exec -i "$P-$m" nca "$@"
}
mx() { local m=$1; shift; timeout "${MX_TIMEOUT:-120}" docker exec -i "$P-$m" "$@"; }
jget() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
wait_until() { # SECONDS DESCRIPTION CMD...
	local end=$((SECONDS + $1)); shift 2
	until "$@" >/dev/null 2>&1; do [ "$SECONDS" -lt "$end" ] || return 1; sleep 3; done
}

{
	echo "group $G"; date -u +%FT%TZ
	echo "load $(cut -d' ' -f1-3 /proc/loadavg)  procs $(ls /proc | grep -c '^[0-9]')"
	echo "binary $NCA_BIN $(sha256sum "$NCA_BIN" | cut -c1-64)  $("$NCA_BIN" --version)"
	echo "kernel $(uname -r)  bpftrace $(bpftrace --version)"
	echo "image $LIVE_BASE_IMAGE $(docker image inspect -f '{{.Id}}' "$LIVE_BASE_IMAGE" 2>/dev/null)"
	echo "df C: $(df -h /mnt/c | tail -1)"
} >"$W/baseline.txt"
mark start

# ---- the machine image and the fixture ----------------------------------------------------------------------------
if ! docker image inspect "$LIVE_BASE_IMAGE" >/dev/null 2>&1; then
	docker build -q -t "$LIVE_BASE_IMAGE" -f "$HERE/Dockerfile.machine-nopy" "$HERE" >"$W/out/image-build.log" 2>&1
	step image-build $? "$LIVE_BASE_IMAGE $(docker image inspect -f '{{.Id}}' "$LIVE_BASE_IMAGE" 2>/dev/null | cut -c1-19)"
fi
"$LIVE" prepare >"$W/out/prepare.log" 2>&1
step fixture-prepare $? "$(tail -1 "$W/out/prepare.log")"
[ "$FAILED" = 0 ] || { "$LIVE" clean >/dev/null 2>&1; exit 1; }

# A test CA that the machines trust, for the https receiver of the cluster webhook (installed before any daemon starts).
mkdir -p "$W/secret/pki"
d=$W/secret/pki
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$d/ca.key" -out "$d/ca.crt" -subj /CN=cor005-hook-ca -days 2 >/dev/null 2>&1
printf 'subjectAltName=IP:%s.30\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$SUBNET" >"$d/ext"
openssl req -newkey rsa:2048 -nodes -keyout "$d/srv.key" -out "$d/srv.csr" -subj /CN=hook >/dev/null 2>&1
openssl x509 -req -in "$d/srv.csr" -CA "$d/ca.crt" -CAkey "$d/ca.key" -CAcreateserial -out "$d/srv.crt" -days 2 -extfile "$d/ext" >/dev/null 2>&1
for m in m1 m2 m3 m4; do
	docker cp "$d/ca.crt" "$P-$m:/usr/local/share/ca-certificates/cor005-hook.crt" >/dev/null &&
		mx "$m" update-ca-certificates >>"$W/out/ca-install.log" 2>&1 || step ca-install-$m 1
done

# ---- the machines hold no python: before ---------------------------------------------------------------------------
bad=0
for m in m1 m2 m3 m4; do "$HERE/assert-nopy.sh" "$P-$m" >"$W/assert-before-$m.txt" 2>&1 || bad=$((bad + 1)); done
step machines-no-python-before "$bad" "m1-m4 $(cat "$W"/assert-before-*.txt | grep -E ' (command_v|rootfs|dockerdata|libpython)=' | sed "s/^$P-//" | tr '\n' ';')"

# PID namespaces of the machines (a process of a machine is told by it).
: >"$W/machines.txt"
for m in m1 m2 m3 m4; do
	pid=$(docker inspect -f '{{.State.Pid}}' "$P-$m")
	echo "$m $pid $(sudo -n readlink /proc/"$pid"/ns/pid | tr -dc 0-9) $(docker inspect -f '{{.Id}}' "$P-$m")" >>"$W/machines.txt"
done

sudo -n readlink /proc/"$(docker inspect -f '{{.State.Pid}}' "$P-client")"/ns/pid | tr -dc 0-9 >"$W/client-ns.txt"

# ---- the tracer ------------------------------------------------------------------------------------------------------
sudo -n chrt -f 20 env BPFTRACE_MAX_STRLEN=1024 BPFTRACE_PERF_RB_PAGES=2048 bpftrace "$HERE/exectrace.bt" >"$W/exec.out" 2>"$W/exec.err" &
wait_until 90 "tracer attached" grep -q '^B ' "$W/exec.out"
step tracer-attached $? "$(head -c 100 "$W/exec.err" | tr '\n' ' ')"
echo "clock $(python3 -c 'import time; print(time.time_ns(), time.monotonic_ns())')" >"$W/clock.txt"
mark trace-start
[ "$FAILED" = 0 ] || { sudo -n pkill -INT -f "bpftrace $HERE/exectrace.bt"; "$LIVE" clean >/dev/null 2>&1; exit 1; }

# The receiver of the webhook, in the client container (python there; not a machine).
HOOK_SECRET=$(openssl rand -hex 16)
docker cp "$d" "$P-client:/tmp/pki" >/dev/null
docker cp "$HERE/hook_recv.py" "$P-client:/tmp/hook_recv.py" >/dev/null
docker exec -d -e PYTHONPATH=/sdk/src -e HOOK_SECRET="$HOOK_SECRET" "$P-client" python3 /tmp/hook_recv.py
sleep 2

# ---- install, init, two joins ------------------------------------------------------------------------------------------
rc=0
for m in m1 m2 m3 m4; do
	docker cp "$NCA_BIN" "$P-$m:/usr/local/bin/nca" >/dev/null || rc=1
	nca "$m" install >>"$W/out/install.log" 2>&1 || rc=1
	wait_until 60 "socket $m" docker exec "$P-$m" test -S /run/nca/nca.sock || rc=1
done
step install-4-machines $rc "nca install on m1-m4"

nca m1 --json init --name "$P" --advertise "$SUBNET.11:7400" >"$W/secret/init.json" 2>"$W/out/init.err"
rc=$?
python3 -c 'import json; print(json.load(open("'"$W"'/secret/init.json"))["api_key"])' >"$LIVE_WORK/api_key" 2>/dev/null || rc=1
step init-m1 $rc "cluster status: $(nca m1 --json cluster status 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print(len(d.get("voter_ids", [])), "voter")' 2>/dev/null)"

join_machine() { # MACHINE PEER ROLE [extra join flags]
	local m=$1 peer=$2 role=$3 token
	shift 3
	token=$(nca "$peer" --json machine invite --role "$role" 2>>"$W/out/join.err" | jget value) || return 1
	printf '%s\n' "$token" | nca "$m" join --peer "$SUBNET.1${peer#m}:7400" --token-stdin --advertise "$SUBNET.1${m#m}:7400" "$@" >>"$W/out/join.log" 2>>"$W/out/join.err"
}
join_machine m2 m1 controller --ingress
step join-m2-controller-ingress $?
join_machine m3 m2 worker
step join-m3-worker $?
active3() { nca m1 --json machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(not (len(i)==3 and all(x["state"]=="active" for x in i)))'; }
wait_until 150 "3 machines active" active3
step machines-3-active $? "$(nca m1 --json machines 2>/dev/null | python3 -c 'import json,sys; print([x["state"] for x in json.load(sys.stdin)["items"]])' 2>/dev/null)"
mark cluster-up

# ---- the SDK from the client container -------------------------------------------------------------------------------------
CX_TIMEOUT=900 "$LIVE" client m2 env HOOK_SECRET="$HOOK_SECRET" HOOK_URL="https://$SUBNET.30:8443/hook" python3 - <"$HERE/steps.py" >"$W/out/steps-sdk.log" 2>&1
echo "sdk client exit $?" >>"$W/out/steps-sdk.log"
grep '^STEP ' "$W/out/steps-sdk.log" | sed 's/^STEP /STEP sdk:/' | tee -a "$W/steps.log"
FAILED=$((FAILED + $(grep '^STEP ' "$W/out/steps-sdk.log" | grep -c ' FAIL')))
mark sdk-done

# The health path of `flaky`: its first call answered 500, the next ones 200 (read in the pod's container).
: >"$W/health-calls.txt"
for m in m1 m2 m3; do
	for id in $(mx "$m" docker ps -q 2>/dev/null); do
		mx "$m" docker exec "$id" cat /tmp/health.log 2>/dev/null | sed "s/^/$m $id /" >>"$W/health-calls.txt"
	done
done
fails=$(grep -c ' status=500 ' "$W/health-calls.txt")
oks=$(grep -c ' status=200 ' "$W/health-calls.txt")
step health-fails-once-then-recovers $([ "$fails" = 1 ] && [ "$oks" -ge 2 ] && echo 0 || echo 1) "calls with 500: $fails, with 200: $oks, probe user agents: $(grep -o 'ua=[^ ]*' "$W/health-calls.txt" | sort | uniq -c | tr '\n' ' ')"

if [ "$G" = mut ]; then
	step control-stops-after-deploy 0 "the negative control runs install, init, two joins and the deploy only"
else
	# ---- webhook deliveries, scheduled runs, failing CLI operations -----------------------------------------------------
	sleep 5
	rows=$(docker exec "$P-client" cat /tmp/hook.log 2>/dev/null | wc -l)
	ver=$(docker exec "$P-client" cat /tmp/hook.log 2>/dev/null | grep -c '"verified": true')
	step webhook-deliveries-verified $([ "$ver" -ge 1 ] && [ "$ver" = "$rows" ] && echo 0 || echo 1) "receiver rows $rows, signature verified $ver, types: $(docker exec "$P-client" cat /tmp/hook.log | python3 -c 'import sys,json,collections; print(dict(collections.Counter(json.loads(l)["type"] for l in sys.stdin)))')"

	nca m1 --json app get no-such-app >"$W/out/fail-app-get.txt" 2>&1; r1=$?
	nca m1 --json job trigger no-such-job >"$W/out/fail-job-trigger.txt" 2>&1; r2=$?
	printf 'not-a-token\n' | nca m3 join --peer "$SUBNET.11:7400" --token-stdin --advertise "$SUBNET.13:7400" >"$W/out/fail-join.txt" 2>&1; r3=$?
	step failing-cli-operations $([ "$r1" != 0 ] && [ "$r2" != 0 ] && [ "$r3" != 0 ] && echo 0 || echo 1) "exit codes: app get $r1, job trigger $r2, join with a bad token $r3; first lines: $(head -c 80 "$W/out/fail-app-get.txt" | tr '\n' ' ') | $(head -c 80 "$W/out/fail-job-trigger.txt" | tr '\n' ' ') | $(head -c 80 "$W/out/fail-join.txt" | tr '\n' ' ')"
	for c in "status" "cluster status" "machines" "apps" "jobs" "job runs" "webhook list" "webhook deliveries hook1" "events --limit 5"; do
		nca m1 --json $c >"$W/out/read-${c// /-}.json" 2>&1 || echo "read failed: $c" >>"$W/out/read-failures.txt"
	done
	step cli-reads $([ ! -s "$W/out/read-failures.txt" ] && echo 0 || echo 1) "nine read commands on m1"

	# ---- one backup, a damaged copy refused, the restore of the good one on the fresh machine m4 --------------------------------
	nca m1 cluster backup --out /root/backup.db >"$W/out/backup.txt" 2>&1
	step backup $? "$(head -c 120 "$W/out/backup.txt" | tr '\n' ' ') size $(mx m1 stat -c %s /root/backup.db 2>/dev/null)"
	nca m1 cluster restore-authority --out /root/authority.json >"$W/out/authority.txt" 2>&1
	step restore-authority-export $?
	docker cp "$P-m1:/root/backup.db" "$W/secret/backup.db" >/dev/null && docker cp "$P-m1:/root/authority.json" "$W/secret/authority.json" >/dev/null
	sha=$(sha256sum "$W/secret/authority.json" | cut -c1-64)
	cp "$W/secret/backup.db" "$W/secret/bad.db"
	printf '\377\377\377\377' | dd of="$W/secret/bad.db" bs=1 seek=8192 conv=notrunc 2>/dev/null
	for f in backup.db bad.db authority.json; do docker cp "$W/secret/$f" "$P-m4:/root/$f" >/dev/null; done
	mark restore-start
	nca m4 init --name restored --advertise "$SUBNET.14:7400" --restore /root/bad.db --restore-authority /root/authority.json --restore-authority-sha256 "$sha" >"$W/out/restore-bad.txt" 2>&1; rb=$?
	nca m4 --json cluster status >/dev/null 2>&1; rs=$?
	step restore-damaged-refused $([ "$rb" != 0 ] && [ "$rs" != 0 ] && echo 0 || echo 1) "damaged copy: init exit $rb, m4 still uninitialised (status exit $rs): $(head -c 120 "$W/out/restore-bad.txt" | tr '\n' ' ')"
	nca m4 --json init --name restored --advertise "$SUBNET.14:7400" --restore /root/backup.db --restore-authority /root/authority.json --restore-authority-sha256 "$sha" >"$W/secret/restore.json" 2>"$W/out/restore.err"
	step restore-on-fresh-machine $? "$(head -c 160 "$W/out/restore.err" | tr '\n' ' ')"
	mark restore-done
	ready4() { nca m4 --json app status web | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["ready_pods"] < 1)' && nca m4 --json app status flaky | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["ready_pods"] < 1)'; }
	wait_until 240 "apps ready on m4" ready4
	step restored-apps-ready $? "$(nca m4 --json apps 2>/dev/null | python3 -c 'import json,sys; print(sorted(a["id"] for a in json.load(sys.stdin)["items"]))' 2>/dev/null) jobs $(nca m4 --json jobs 2>/dev/null | python3 -c 'import json,sys; print(sorted(a["id"] for a in json.load(sys.stdin)["items"]))' 2>/dev/null) machines $(nca m4 --json machines 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["items"]))' 2>/dev/null)"

	# ---- keep tracing until the window is long enough; the scheduled job `tick` runs every minute ------------------------------
	t0=$(awk '/^B /{print $2}' "$W/exec.out")
	while :; do
		el=$(( ( $(python3 -c 'import time; print(time.monotonic_ns())') - t0 ) / 1000000000 ))
		[ "$el" -ge "$MIN_TRACE" ] && break
		nca m4 --json status >/dev/null 2>&1
		sleep 30
	done
	nca m4 --json job runs tick >"$W/out/tick-runs-restored.json" 2>&1
	nca m1 --json job runs tick >"$W/out/tick-runs-original.json" 2>&1
	python3 - "$W" <<'PY'
import json, sys
w = sys.argv[1]
for name in ("original", "restored"):
    try:
        runs = json.load(open(f"{w}/out/tick-runs-{name}.json"))["items"]
    except Exception as error:
        print(f"tick runs {name}: unreadable {error}")
        continue
    print(f"tick runs {name}: {len(runs)} states {sorted({r['state'] for r in runs})} triggers {sorted({r.get('trigger') for r in runs})}")
PY
fi

# ---- the machines hold no python: after; ldd; the daemon's mappings and cgroup ---------------------------------------------------------
bad=0
for m in m1 m2 m3 m4; do "$HERE/assert-nopy.sh" "$P-$m" >"$W/assert-after-$m.txt" 2>&1 || bad=$((bad + 1)); done
step machines-no-python-after "$bad" "m1-m4 $(cat "$W"/assert-after-*.txt | grep -E ' (command_v|rootfs|dockerdata|libpython)=' | sed "s/^$P-//" | tr '\n' ';')"
{
	echo "== ldd on the host: $NCA_BIN"; ldd "$NCA_BIN"
	echo "== ldd in m1: /usr/local/bin/nca"; mx m1 ldd /usr/local/bin/nca
	echo "== DT_NEEDED"; readelf -d "$NCA_BIN" | grep NEEDED
	echo "== python in the dynamic symbols or strings of the binary"; readelf --dyn-syms -W "$NCA_BIN" | grep -ci python; strings -a "$NCA_BIN" | grep -ci 'libpython'
} >"$W/ldd.txt" 2>&1
"$HERE/collect-service.sh" "$W"
mark end

# ---- stop the tracer ------------------------------------------------------------------------------------------------------------------------
sudo -n pkill -INT -f "bpftrace $HERE/exectrace.bt"
wait_until 90 "tracer ended" grep -q '^E ' "$W/exec.out"
step tracer-ended $? "lost events: $(grep -ci lost "$W/exec.err")"
docker exec "$P-client" cat /tmp/hook.log >"$W/hook-receiver.log" 2>/dev/null
echo "$FAILED steps failed" | tee -a "$W/steps.log"
