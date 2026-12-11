#!/usr/bin/env bash
# Fourth set of live checks: the sentences of four launch-set records that no other live step shows (launch-set-2.md section 2).
# The same style as blockers2.sh and blockers3.sh, one verdict line per criterion:
#
#   PASS <record id> <criterion and what was measured>
#   FAIL <record id> <what was measured>
#   NOTE <record id> <what this run does not show>
#
# A verdict line is printed only by a comparison made in this script; a measurement that came back empty is a FAIL. Exit status
# is the number of FAIL lines. Diagnostics: $WORK/blockers4.log (no key, token or secret value).
#
#   scripts/live/blockers4.sh            build the machine image, start three machines (m1 init, m2 controller with ingress, m3
#                                        controller), a client container with the nca CLI and the SDK source, and a registry:2
#                                        container on the cluster network, then run every step
#   scripts/live/blockers4.sh --attach   run on the machines of an earlier LIVE_KEEP=1 run (WORK must be that run's directory)
#   BLK4_ONLY="COR301CPU" scripts/live/blockers4.sh --attach
#
# Steps:
#   EDGE203    EDGE-203 live: an app whose tag does not exist in the cluster's own registry:2 is refused through the Python SDK
#              (ValidationError at pod_spec.image naming the image, from a wheel built from this clone) and through
#              `nca app deploy -f` (non-zero exit, the same message); nothing was committed (revision, events, `nca app pods`,
#              `docker ps -a` on every machine); the same call with a tag that exists commits
#   COR213     COR-213 item (11): scale down by 1 an app that traps SIGTERM, writes `sigterm <time>` to a file on a local
#              persistent volume and exits 3 s later, behind a route hit 20 times per second with the answering pod named;
#              then an app that ignores SIGTERM, 5 times; the negative controls are made inside the step on the real history
#   COR212HOLD COR-212 item (2) as one run: ready 503 / live 200 on one of 3 pods behind a route for 5 minutes of real time
#   COR301CPU  COR-301 live: 0.25-core request, a busy loop in each pod, Autoscale with the default CPU rule, the oracle's count
#              from the measured CPU samples, back to min after the load stops (scale_down_cooldown 30 s)
#
# Clocks: every time of COR-213, COR-212 and COR-301 is on the BOOTTIME clock (the clock behind /proc/uptime). Pods, the machine
# containers and this host share one kernel, so a pod's own /proc/uptime reading, the host's `mono_ms`, bt_stream.py's request
# stamps, bt_watch.py's pod-list stamps and the arrival stamps of the Docker events are the same scale; the COR213 step prints a
# three-way reading (host, machine, pod) to show it.
#
# Environment: NCA_BIN (default daemon/target/release/nca), LIVE_KEEP=1, LIVE_PREFIX (nca-z2), LIVE_SUBNET_PREFIX (172.31.250),
# LIVE_CPUS (2), LIVE_MEMORY (2g), WORK.
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
MODE=${1:-full}
LIVE_PREFIX=${LIVE_PREFIX:-nca-z2}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250}
LIVE_MEMORY=${LIVE_MEMORY:-2g}
LIVE_MACHINES=3
WORK=${WORK:-$ROOT/target/live/blockers4}
LOG=$WORK/blockers4.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
mkdir -p "$WORK"
if [ "$MODE" != --attach ]; then : >"$LOG"; fi
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
MACHINES=(m1 m2 m3)
CLIENT_IMAGE=${Z2_CLIENT_IMAGE:-python:3.11-slim-trixie} # lib.sh defaults to bookworm; the nca binary needs the glibc of trixie
# the images the daemon itself starts, taken from its source so the machines never pull them
CADDY_IMAGE=$(sed -n 's/^pub const CADDY_IMAGE: &str = "\(.*\)";/\1/p' "$ROOT/daemon/src/proxy/mod.rs")
RESOLVER_IMAGE=$(sed -n 's/^pub const RESOLVER_IMAGE: &str = "\(.*\)";/\1/p' "$ROOT/daemon/src/proxy/mod.rs")
LIVE_IMAGES=(busybox:stable alpine:3.20 "$CADDY_IMAGE" "$RESOLVER_IMAGE")
REGISTRY_IMAGE=registry:2.8.3
REG_IP=${LIVE_SUBNET_PREFIX}.40
REG=$REG_IP:5000
CONTROLLERS="m1 m2 m3"
MIB=1048576
KEY_FILE=$WORK/api_key

BLK_FAIL=0
BLK_SEEN=0

cleanup() {
	jobs -p | xargs -r kill 2>/dev/null
	touch "$WORK"/*.flow.stop 2>/dev/null
	if [ "$MODE" = --attach ] || [ "${LIVE_KEEP:-0}" = 1 ]; then log "machines left running"; else teardown_all4; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

pass() { printf 'PASS %s %s\n' "$1" "$2"; log "PASS $1 $2"; BLK_SEEN=$((BLK_SEEN + 1)); }
fail() { printf 'FAIL %s %s\n' "$1" "$2"; log "FAIL $1 $2"; BLK_SEEN=$((BLK_SEEN + 1)); BLK_FAIL=$((BLK_FAIL + 1)); }
note() { printf 'NOTE %s %s\n' "$1" "$2"; log "NOTE $1 $2"; }
verdict() { if [ "$2" = 1 ]; then pass "$1" "$3"; else fail "$1" "$3"; fi; }

blk() {
	local id=$1 fn=$2 before
	if [ -n "${BLK4_ONLY:-}" ]; then case " $BLK4_ONLY " in *" $id "*) ;; *) return ;; esac; fi
	log "--- step $id"
	printf 'STEP %s\n' "$id"
	before=$BLK_SEEN
	"$fn" || true
	if [ "$BLK_SEEN" = "$before" ]; then fail "$id" "the step printed no verdict"; fi
}

teardown_all4() {
	docker rm -f "$(ctr registry)" >/dev/null 2>&1 || true
	teardown
	docker rmi "$LIVE_IMAGE" >/dev/null 2>&1 || true
}

# ── helpers (the ones of blockers3.sh these steps need) ──────────────────────────────────────

on_m1() { mx m1 sh -c "cat > /tmp/$1"; }
nca_q() {
	local m
	for m in $CONTROLLERS; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1 </dev/null; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }
machines_up() { nca_q machines | python3 "$HERE/lj.py" machines-up "$1"; }
mono_ms() { awk '{ printf "%d", $1 * 1000 }' /proc/uptime; }
until_ms() { while [ "$(mono_ms)" -lt "$1" ]; do sleep 0.25; done; }
deploy_file() {
	if [ -n "${2:-}" ]; then MX_TIMEOUT=$(($2 + 60)) nca_on m1 app deploy -f "/tmp/$1" --wait "${2}s"; else nca_on m1 app deploy -f "/tmp/$1"; fi
}
# mkdeploy ID WAIT_S [mkapp flags...]: deploy through m1; WAIT_S "" = do not wait
mkdeploy() {
	local id=$1 wait=$2
	shift 2
	python3 "$HERE/mkapp.py" "$id" "$@" | on_m1 "b4-$id.json" && deploy_file "b4-$id.json" "$wait" >>"$LOG" 2>&1
}
app_field() { nca_q app status "$1" | python3 "$HERE/lj.py" get "$2"; }
ctns_on() {
	mx "$1" docker ps --filter label=nca.op=instance --format '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.allocated_at"}} {{.Label "nca.generation"}} {{.Names}}' </dev/null 2>/dev/null
}
# ctn_ids APP: "machine container-id" for each running container of the app
ctn_ids() { local m; for m in "${MACHINES[@]}"; do machine_running "$m" || continue; ctns_on "$m" | awk -v m="$m" -v a="$1/" 'index($2, a) == 1 { print m, $1 }'; done; }
ctn_ip() { mx "$1" docker exec "$2" hostname -i </dev/null | awk '{print $1}'; }
pod_id_by_ip() { nca_q app pods "$1" </dev/null | python3 -c 'import json,sys; print(next((p["id"] for p in json.load(sys.stdin)["items"] if sys.argv[1] in p.get("addresses", [])), ""))' "$2"; }
pod_addrs() { nca_q app pods "$1" </dev/null | python3 -c 'import json,sys; print("\n".join(sorted(a for p in json.load(sys.stdin)["items"] if p.get("ready") for a in p.get("addresses", []))))'; }
app_nw() { local id=$1 scale=$2 cmd=$3; shift 3; mkdeploy "$id" "" --image busybox:stable --scale "$scale" --cpu 0.05 --mem 48 --health / --cmd "$cmd" "$@"; }
# watch_start NAME APPS SECONDS PERIOD: bt_watch.py in the background through m1, output $WORK/NAME.pw
watch_start() {
	rm -f "$WORK/$1.pw"
	python3 "$HERE/bt_watch.py" "https://$(ip_of m1):7400" "$WORK/auth.hdr" "$2" "$3" "$4" "$WORK/$1.pw" >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/$1.pwpid"
	disown $!
}
watch_stop() { if [ -f "$WORK/$1.pwpid" ]; then kill "$(cat "$WORK/$1.pwpid")" 2>/dev/null; rm -f "$WORK/$1.pwpid"; fi; }
# stream_start NAME IP HOST: 20 requests per second to the ingress at IP, answers kept in $WORK/NAME.flow
stream_start() {
	rm -f "$WORK/$1.flow" "$WORK/$1.flow.stop"
	FLOW_PERIOD=0.05 python3 "$HERE/bt_stream.py" "$WORK/$1.flow" "$2" "$3" 3 >/dev/null 2>>"$LOG" &
	echo $! >"$WORK/$1.spid"
	disown $!
}
stream_stop() {
	touch "$WORK/$1.flow.stop"
	if [ -f "$WORK/$1.spid" ]; then for _ in $(seq 1 100); do kill -0 "$(cat "$WORK/$1.spid")" 2>/dev/null || break; sleep 0.2; done; fi
	rm -f "$WORK/$1.flow.stop" "$WORK/$1.spid"
}
# events_start: on every machine a listener that stamps each container event with /proc/uptime when it arrives
events_start() {
	local m
	for m in "${MACHINES[@]}"; do
		mx "$m" sh -c 'pkill -f "docker events" ; pkill -f evl.sh ; rm -f /root/ev.log; true' >/dev/null 2>&1 </dev/null
		printf '%s\n' "docker events --filter type=container --format '{{.Action}} {{.Actor.Attributes.name}} sig={{.Actor.Attributes.signal}}' | while read -r l; do read -r u _ < /proc/uptime; echo \"\$u \$l\"; done" | mx "$m" sh -c 'cat > /root/evl.sh'
		docker exec -d "$(ctr "$m")" sh -c 'sh /root/evl.sh > /root/ev.log 2>&1'
	done
	sleep 1
}
# ev_destroyed M NAME: the destroy event of that container has arrived
# (a slot's container keeps its name from one instance to the next, so the count is compared with the count before the stop)
ev_ndestroy() { mx "$1" grep -c " destroy $2 " /root/ev.log </dev/null; }
ev_destroyed() { [ "$(ev_ndestroy "$1" "$2")" -gt "$3" ]; }

# ── setup ───────────────────────────────────────────────────────────────────────────────────

join4() { # M [FLAGS]: a controller, invited and joined through m1
	local m=$1 out join
	shift
	out=$(nca_on m1 machine invite --role controller) || return 1
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$m"):7400" "$@" >>"$LOG"
}

setup4() {
	local m free
	[ -x "$NCA_BIN" ] || { log "NCA_BIN=$NCA_BIN is not an executable"; return 1; }
	free=$(df -BG --output=avail /mnt/c 2>/dev/null | tail -1 | tr -dc '0-9')
	[ -z "$free" ] || [ "$free" -gt 30 ] || { log "host disk has only ${free} GB free"; return 1; }
	teardown_all4
	build_machine_image || return 1
	pull_and_save_images || return 1
	docker image inspect "$REGISTRY_IMAGE" >/dev/null 2>&1 || timeout 600 docker pull -q "$REGISTRY_IMAGE" >>"$LOG" 2>&1 || return 1
	docker image inspect "$CLIENT_IMAGE" >/dev/null 2>&1 || timeout 600 docker pull -q "$CLIENT_IMAGE" >>"$LOG" 2>&1 || return 1
	start_machines || return 1
	docker run -d --name "$(ctr registry)" --network "$LIVE_NET" --ip "$REG_IP" --cpus 1 --memory 512m "$REGISTRY_IMAGE" >>"$LOG" 2>&1 || return 1
	for m in "${MACHINES[@]}"; do
		wait_until 180 "inner docker on $m" inner_docker_up "$m" || return 1
		# the engines list the cluster's registry as insecure (plain http), as the SDK harness does
		printf '{\n  "bip": "10.210.0.1/24",\n  "storage-driver": "overlay2",\n  "log-driver": "json-file",\n  "log-opts": {"max-size": "10m", "max-file": "2"},\n  "insecure-registries": ["%s"]\n}\n' "$REG" |
			mx "$m" sh -c 'cat > /etc/docker/daemon.json' || return 1
		mx "$m" systemctl restart docker || return 1
		wait_until 120 "inner docker on $m after restart" inner_docker_up "$m" || return 1
		timeout 600 docker exec -i "$(ctr "$m")" docker load <"$WORK/images.tar" >>"$LOG" 2>&1 || return 1
		docker cp "$NCA_BIN" "$(ctr "$m"):/usr/local/bin/nca" >>"$LOG" 2>&1 || return 1
	done
	rm -f "$WORK/images.tar"
	wait_until 60 "registry answers" curl -fsS -m 3 "http://$REG/v2/" || return 1
	# one small image in the registry: busybox as z2/small:v1
	mx m1 docker tag busybox:stable "$REG/z2/small:v1" >>"$LOG" 2>&1 && mx m1 docker push "$REG/z2/small:v1" >>"$LOG" 2>&1 || return 1
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || return 1
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	(umask 077 && MX_TIMEOUT=180 nca_on m1 init --name z2 --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE") || return 1
	CONTROLLERS="m1"
	join4 m2 --ingress || return 1
	CONTROLLERS="m1 m2"
	join4 m3 || return 1
	CONTROLLERS="m1 m2 m3"
	wait_until 120 "3 machines up" machines_up 3 || return 1
	start_client4 || return 1
}

# start_client4: python:3.11-slim-trixie (the glibc of the machines, so the nca binary runs in it) with the SDK source at /sdk
# (read-only), the nca binary and a CLI context `live` for the cluster; no Docker.
start_client4() {
	docker rm -f "$(ctr client)" >/dev/null 2>&1 || true
	docker run -d --name "$(ctr client)" --network "$LIVE_NET" --ip "$CLIENT_IP" --cpus 1 --memory 1g \
		-v "$ROOT/sdk/python:/sdk:ro" -e PYTHONDONTWRITEBYTECODE=1 "$CLIENT_IMAGE" sleep infinity >>"$LOG" 2>&1 || return 1
	docker cp "$NCA_BIN" "$(ctr client):/usr/local/bin/nca" >>"$LOG" 2>&1 || return 1
	docker exec "$(ctr client)" mkdir -p /tmp/work/home >>"$LOG" 2>&1
	docker exec -i -e HOME=/tmp/work/home "$(ctr client)" nca context add live --endpoint "$(ip_of m1):7400" --api-key-stdin <"$KEY_FILE" >>"$LOG" 2>&1 || return 1
}
setup_auth() { (umask 077 && printf 'Authorization: Bearer %s\n' "$(cat "$KEY_FILE")" >"$WORK/auth.hdr"); }
# sdk_py CODE: Python 3.11 and the SDK source (PYTHONPATH) in the client container, the endpoint of m1 and the init key in the
# environment; stdout returned.
sdk_py() {
	printf '%s\n' "$1" | docker exec -i -e PYTHONPATH=/sdk/src -e "NCA_ENDPOINT=https://$(ip_of m1):7400" \
		-e "NCA_API_KEY=$(cat "$KEY_FILE")" "$(ctr client)" timeout 300 python3 - 2>>"$LOG"
}

# ── the query pod and the control endpoint of COR-212 ────────────────────────────────────────

# ctl_cmd ID: a pod with /cgi-bin/h answering per /tmp/ready, /tmp/live and /tmp/delay, logging every probe on arrival
ctl_cmd() {
	local script b64
	script='#!/bin/sh
q="$QUERY_STRING"
case "$q" in *probe=live*) f=/tmp/live;; *) f=/tmp/ready;; esac
c=$(cat $f 2>/dev/null); [ -n "$c" ] || c=200
echo "$(date +%s) $q $c" >> /tmp/probe.log
d=$(cat /tmp/delay 2>/dev/null); [ -n "$d" ] && sleep $d
printf "Status: %s X\r\n" "$c"
case "$c" in 3*) printf "Location: /\r\n";; esac
printf "Content-Type: text/plain\r\n\r\nok\r\n"'
	b64=$(printf '%s\n' "$script" | base64 -w0)
	printf 'mkdir -p /www/cgi-bin; echo %s | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; echo %s-$(hostname) > /www/index.html; exec httpd -f -p 8080 -h /www' "$b64" "$1"
}
# ensure_dq: the query pod `dq` (alpine has getent). DQM and DQC: its machine and container id.
ensure_dq() {
	if [ -z "${DQC:-}" ] || [ "$(mx "${DQM:-m1}" docker ps -q --filter "id=${DQC:-none}" </dev/null | grep -c .)" != 1 ]; then
		mkdeploy dq 150 --image alpine:3.20 --scale 1 --cpu 0.02 --mem 16 --health none --cmd 'nc -lk -p 8080 -e /bin/cat' || return 1
		wait_until 60 "dq ready" app_ready dq 1 || return 1
		read -r DQM DQC < <(ctn_ids dq | head -n 1)
	fi
	[ -n "${DQC:-}" ]
}

# ── EDGE203 ──────────────────────────────────────────────────────────────────────────────────

# last_event_id: the id of the newest event of the cluster
last_event_id() { nca_q events --limit 1 | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["items"][-1]["id"] if d["items"] else 0)' 2>/dev/null; }
# cx_cli ARGS...: the nca CLI in the client container (context live); stdout, stderr and the exit status in $WORK/cli.{out,err,rc}
cx_cli() {
	docker exec -e HOME=/tmp/work/home "$(ctr client)" sh -c 'nca "$@" >/tmp/cli.out 2>/tmp/cli.err; echo $? >/tmp/cli.rc' sh "$@"
	docker exec "$(ctr client)" cat /tmp/cli.out >"$WORK/cli.out" 2>/dev/null
	docker exec "$(ctr client)" cat /tmp/cli.err >"$WORK/cli.err" 2>/dev/null
	docker exec "$(ctr client)" cat /tmp/cli.rc >"$WORK/cli.rc" 2>/dev/null
}
# containers_of APP: every container (running or not) of the app on every machine, with its image
containers_of() {
	local m
	for m in "${MACHINES[@]}"; do
		mx "$m" docker ps -a --format '{{.ID}} {{.Image}} {{.Label "nca.alloc"}} {{.Names}}' </dev/null 2>/dev/null | awk -v m="$m" -v a="$1" 'index($3, a "/") == 1 || index($4, "nca-" a "-") == 1 { print m, $0 }'
	done
}

step_edge203() {
	local ok img rev0 rev1 ev0 ev1 out rc sdk_json sdk_cls sdk_msg sdk_path sdk_code cli_msg cli_code cli_json cli_jmsg cli_jpath pods apps left whl sha
	img="$REG/z2/small:nope"
	# the SDK from a wheel built from this clone, in a venv of the client container
	docker exec "$(ctr client)" sh -c 'rm -rf /tmp/src /tmp/dist /tmp/venv && cp -r /sdk /tmp/src && rm -rf /tmp/src/tests /tmp/src/.git && python -m pip install -q build && python -m build --wheel --outdir /tmp/dist /tmp/src && python -m venv /tmp/venv && /tmp/venv/bin/pip install -q /tmp/dist/*.whl' >>"$LOG" 2>&1 || { fail EDGE-203 "the wheel could not be built and installed in the client container"; return 1; }
	whl=$(docker exec "$(ctr client)" sh -c 'ls /tmp/dist/*.whl | xargs -n1 basename')
	sha=$(docker exec "$(ctr client)" sh -c 'sha256sum /tmp/dist/*.whl | cut -c1-16')
	log "EDGE-203 wheel $whl sha256 ${sha}..."
	# the tag exists for the fixed call; the registry answers for it
	[ "$(curl -s -m 5 "http://$REG/v2/z2/small/tags/list" | python3 -c 'import json,sys; print(",".join(json.load(sys.stdin)["tags"]))')" = v1 ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "precondition: the cluster's own registry:2 at $REG holds one repository z2/small with exactly the tag v1 (a busybox image) and not the tag nope"
	rev0=$(nca_q cluster status | python3 "$HERE/lj.py" get revision)
	ev0=$(last_event_id)
	nca_q app pods miss >/dev/null 2>&1 && ok=0 || ok=1
	verdict EDGE-203 "$ok" "precondition: the app miss does not exist (nca app pods miss fails), cluster revision $rev0, newest event $ev0"
	# ── the SDK
	sdk_json=$(printf '%s\n' 'import os, json
from nabedra_container_apps import App, Cluster, PodSpec, ValidationError
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    try:
        c.apps.deploy(App("miss", pod_spec=PodSpec(os.environ["IMG"], cpu=0.05, memory="32Mi", health="/")))
        print(json.dumps({"raised": None}))
    except Exception as e:
        print(json.dumps({"raised": type(e).__name__, "validation": isinstance(e, ValidationError), "code": getattr(e, "code", None),
                          "message": getattr(e, "message", None), "path": getattr(e, "path", None), "str": str(e)}))' |
		docker exec -i -e IMG="$img" -e "NCA_ENDPOINT=https://$(ip_of m1):7400" -e "NCA_API_KEY=$(cat "$KEY_FILE")" "$(ctr client)" timeout 120 /tmp/venv/bin/python - 2>>"$LOG")
	log "EDGE-203 SDK: $sdk_json"
	sdk_cls=$(printf '%s' "$sdk_json" | python3 "$HERE/lj.py" get raised)
	sdk_msg=$(printf '%s' "$sdk_json" | python3 "$HERE/lj.py" get message)
	sdk_path=$(printf '%s' "$sdk_json" | python3 "$HERE/lj.py" get path)
	sdk_code=$(printf '%s' "$sdk_json" | python3 "$HERE/lj.py" get code)
	[ "$sdk_cls" = ValidationError ] && [ "$(printf '%s' "$sdk_json" | python3 "$HERE/lj.py" get validation)" = true ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 4) Cluster(...).apps.deploy(App('miss', image $img)) from the client container ($whl, sha256 ${sha}...) raises $sdk_cls (code $sdk_code)"
	case $sdk_path in *pod_spec.image) ok=1 ;; *) ok=0 ;; esac
	verdict EDGE-203 "$ok" "(sentence 4) the error's path is '$sdk_path' (want it to end in pod_spec.image)"
	case $sdk_msg in *"$img"*) ok=1 ;; *) ok=0 ;; esac
	verdict EDGE-203 "$ok" "(sentence 4) the message names the image: \"$sdk_msg\""
	# ── the CLI
	python3 "$HERE/mkapp.py" miss --image "$img" --scale 1 --cpu 0.05 --mem 32 --health / >"$WORK/miss.json"
	docker cp "$WORK/miss.json" "$(ctr client):/tmp/miss.json" >>"$LOG" 2>&1
	cx_cli app deploy -f /tmp/miss.json
	rc=$(cat "$WORK/cli.rc")
	log "EDGE-203 CLI rc $rc stdout: $(tr '\n' ' ' <"$WORK/cli.out" | cut -c1-300) stderr: $(tr '\n' ' ' <"$WORK/cli.err" | cut -c1-400)"
	[ -n "$rc" ] && [ "$rc" != 0 ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 5) nca app deploy -f miss.json (the same app, from the client container) exits $rc (want non-zero)"
	cli_code=$(sed -n 's/^error: \([a-z_]*\): .*/\1/p' "$WORK/cli.err" | head -n 1)
	cli_msg=$(sed -n 's/^error: [a-z_]*: \(.*\)$/\1/p' "$WORK/cli.err" | head -n 1 | sed 's/ (request [^)]*)$//')
	[ -n "$cli_msg" ] && [ "$cli_msg" = "$sdk_msg" ] && [ "$cli_code" = "$sdk_code" ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 5) the CLI's message equals the SDK's (the request ids differ): CLI \"$cli_code: $cli_msg\" against SDK \"$sdk_code: $sdk_msg\""
	cx_cli --json app deploy -f /tmp/miss.json
	cli_json=$(cat "$WORK/cli.err")
	# the CLI appends " (request <id>)" to the message of its --json error body (the plain form does too); the SDK's message has it apart
	cli_jmsg=$(printf '%s' "$cli_json" | python3 -c 'import json,re,sys; print(re.sub(r" \(request [^)]*\)$", "", json.load(sys.stdin)["error"]["message"]))' 2>/dev/null)
	cli_jpath=$(printf '%s' "$cli_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["error"].get("path"))' 2>/dev/null)
	[ -n "$cli_jmsg" ] && [ "$cli_jmsg" = "$sdk_msg" ] && [ "$cli_jpath" = "$sdk_path" ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 5) the CLI's --json error body carries the same message and path as the SDK's exception: message \"$cli_jmsg\", path \"$cli_jpath\""
	# ── nothing committed
	rev1=$(nca_q cluster status | python3 "$HERE/lj.py" get revision)
	[ -n "$rev1" ] && [ "$rev1" = "$rev0" ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 5) the cluster revision after the two refused deploys is $rev1 (before: $rev0)"
	ev1=$(last_event_id)
	[ -n "$ev1" ] && [ "$ev1" = "$ev0" ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(spec) no event was emitted: the newest event id is $ev1 (before: $ev0)"
	pods=$(nca_q app pods miss 2>&1)
	apps=$(nca_q apps | python3 -c 'import json,sys; print(",".join(a["id"] for a in json.load(sys.stdin)["items"]))')
	log "EDGE-203 nca app pods miss: $(printf '%s' "$pods" | tr '\n' ' ' | cut -c1-200); apps: $apps"
	mx m1 nca --json app pods miss >"$WORK/pods.out" 2>/dev/null </dev/null
	rc=$?
	mx m1 nca app pods miss >/dev/null 2>"$WORK/pods.err" </dev/null
	if [ "$rc" = 0 ]; then out=$(python3 "$HERE/lj.py" count <"$WORK/pods.out"); else out="not_found ($(sed -n 's/^error: //p' "$WORK/pods.err" | head -n 1 | cut -c1-80))"; fi
	if [ "$rc" = 0 ]; then [ "$out" = 0 ] && ok=1 || ok=0; else grep -q '^error: not_found' "$WORK/pods.err" && ok=1 || ok=0; fi
	verdict EDGE-203 "$ok" "(sentence 5) nca app pods miss lists no pod: exit $rc, $out; nca apps lists: ${apps:-nothing}"
	left=$(containers_of miss)
	[ -z "$left" ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 5) docker ps -a on m1, m2 and m3 lists no container of the app miss${left:+: $left}"
	left=$(for m in "${MACHINES[@]}"; do mx "$m" docker ps -a --format '{{.Image}}' </dev/null | grep -c 'z2/small' ; done | awk '{s += $1} END {print s + 0}')
	[ "$left" = 0 ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(sentence 5) no container on any machine uses an image of $REG/z2/small ($left found), so nothing was even started for the refused tag"
	# ── the same call after the cause is fixed commits
	python3 "$HERE/mkapp.py" miss --image "$REG/z2/small:v1" --scale 1 --cpu 0.05 --mem 32 --health / --cmd 'mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www' >"$WORK/miss.json"
	docker cp "$WORK/miss.json" "$(ctr client):/tmp/miss.json" >>"$LOG" 2>&1
	cx_cli app deploy -f /tmp/miss.json --wait 120s
	rc=$(cat "$WORK/cli.rc")
	rev1=$(nca_q cluster status | python3 "$HERE/lj.py" get revision)
	[ "$rc" = 0 ] && [ "$rev1" -gt "$rev0" ] && [ "$(app_field miss ready_pods)" = 1 ] && ok=1 || ok=0
	verdict EDGE-203 "$ok" "(spec, control) the same app with the tag that exists ($REG/z2/small:v1) commits: exit $rc, revision $rev0 -> $rev1, ready_pods $(app_field miss ready_pods); the registry and the daemon's resolution work, so the refusal above is the missing tag"
	nca_q app remove miss >>"$LOG" 2>&1
	note EDGE-203 "not shown here (in process, shown by v2_runtime.rs and v2_deploy_history.rs): the 9 calls of 5 apps, the repeated id and the unreachable registry; the negative control (a build that commits the valid apps first); this run is one app, one missing tag, three machines"
	return 0
}

# ── COR213: item (11) ────────────────────────────────────────────────────────────────────────

# sgt_script ID MODE(trap|ignore): the pod's process. It serves "ID-<hostname>" on 8080 (health path /healthz), keeps its volume
# at /data and, on SIGTERM, either writes `sigterm <uptime seconds>` to /data/sigterm.log and exits 3 s later (trap), or only
# writes `ignored <uptime>` to /data/ignored.log and carries on (ignore).
sgt_script() {
	case $2 in
	trap) sed "s/@ID@/$1/" <<'EOS' ;;
mkdir -p /www /data
echo @ID@-$(hostname) > /www/index.html
echo ok > /www/healthz
httpd -f -p 8080 -h /www &
trap 'read u _ < /proc/uptime; echo "sigterm $u" >> /data/sigterm.log; sync; sleep 3; exit 0' TERM
while true; do sleep 1 & wait $!; done
EOS
	*) sed "s/@ID@/$1/" <<'EOS' ;;
mkdir -p /www /data
echo @ID@-$(hostname) > /www/index.html
echo ok > /www/healthz
httpd -f -p 8080 -h /www &
trap 'read u _ < /proc/uptime; echo "ignored $u" >> /data/ignored.log' TERM
while true; do sleep 1 & wait $!; done
EOS
	esac
}
sgt_cmd() { printf 'echo %s | base64 -d > /tmp/run.sh; exec sh /tmp/run.sh' "$(sgt_script "$1" "$2" | base64 -w0)"; }
# sgt_deploy ID MODE SCALE WAIT_S: the app with a route, a local persistent volume (retained) and health /healthz
sgt_deploy() {
	mkdeploy "$1" "$4" --image busybox:stable --scale "$3" --cpu 0.05 --mem 48 --health /healthz --cmd "$(sgt_cmd "$1" "$2")" --route "$1.z2.test" --volume "/data:$1v:persistent:64"
}
# sgt_before APP FILE: "machine container name ordinal hostname ip podid volume-source" for every running container of the app
sgt_before() {
	local m cid alloc a b nm host ip pod src
	: >"$2"
	for m in "${MACHINES[@]}"; do
		ctns_on "$m" | awk -v a="$1/" 'index($2, a) == 1 { print $1, $2, $5 }' | while read -r cid alloc nm; do
			host=$(mx "$m" docker exec "$cid" hostname </dev/null)
			ip=$(ctn_ip "$m" "$cid")
			pod=$(pod_id_by_ip "$1" "$ip")
			src=$(mx "$m" docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$cid" </dev/null)
			echo "$m $cid $nm ${alloc##*/} $host $ip $pod $src" >>"$2"
		done
	done
}

step_cor213() {
	local ok nd m1c ip2 app=sgt t0 t1 before victim vm vcid vname vord vhost vip vpod vsrc dir h1 h2 hm hp i out line n gone lo hi k15 k9 die
	ip2=$(ip_of m2)
	dir=$WORK/cor213
	mkdir -p "$dir"
	events_start
	# ── the app that traps SIGTERM: 3 pods, a route, a local persistent volume
	sgt_deploy $app trap 3 150 || { fail COR-213 "deploy of $app failed"; return 1; }
	wait_until 60 "$app via m2" curl -fsS -m 3 -o /dev/null -H "Host: $app.z2.test" "http://$ip2/" || { fail COR-213 "$app.z2.test does not answer through m2"; return 1; }
	sgt_before $app "$dir/$app.before"
	[ "$(grep -c . "$dir/$app.before")" = 3 ] && ok=1 || ok=0
	verdict COR-213 "$ok" "precondition: app $app has 3 ready pods behind $app.z2.test (container list: $(awk '{print $1":"$4}' "$dir/$app.before" | paste -sd' '))"
	# the clock: the host, a machine and a pod read /proc/uptime within one bracket
	read -r vm vcid _ <"$dir/$app.before"
	h1=$(mono_ms)
	hm=$(mx "$vm" cut -d' ' -f1 /proc/uptime </dev/null)
	hp=$(mx "$vm" docker exec "$vcid" cut -d' ' -f1 /proc/uptime </dev/null)
	h2=$(mono_ms)
	python3 - "$h1" "$h2" "$hm" "$hp" <<'PY' && ok=1 || ok=0
import sys
h1, h2 = int(sys.argv[1]), int(sys.argv[2])
vals = [int(float(x) * 1000) for x in sys.argv[3:5]]
sys.exit(0 if all(h1 - 20 <= v <= h2 + 20 for v in vals) else 1)
PY
	verdict COR-213 "$ok" "clocks: /proc/uptime read on the host between $h1 and $h2 ms, then on machine $vm ($hm s) and in a pod of $app ($hp s): the three are one clock (every time below is on it: the file's line, the request log, the pod-list readings, the Docker events and the stop command)"
	# ── run 1: scale down by 1 with traffic and the file
	stream_start $app "$ip2" "$app.z2.test"
	watch_start $app $app 150 0.1
	sleep 10
	sgt_before $app "$dir/$app.before"
	victim=$(sort -k4,4n "$dir/$app.before" | tail -n 1)
	read -r vm vcid vname vord vhost vip vpod vsrc <<<"$victim"
	log "COR-213 victim: $vm $vcid $vname slot $vord host $vhost pod $vpod volume $vsrc"
	nd=$(ev_ndestroy "$vm" "$vname")
	t0=$(mono_ms)
	sgt_deploy $app trap 2 ""
	t1=$(mono_ms)
	wait_until 60 "$vname destroyed" ev_destroyed "$vm" "$vname" "$nd"
	sleep 6
	stream_stop $app
	watch_stop $app
	cp "$WORK/$app.flow" "$dir/$app.flow"
	cp "$WORK/$app.pw" "$dir/$app.pw"
	mx "$vm" cat /root/ev.log </dev/null >"$dir/$app.ev"
	mx "$vm" cat "$vsrc/sigterm.log" </dev/null >"$dir/$app.sig" 2>>"$LOG"
	log "COR-213 file on $vm: $(tr '\n' ';' <"$dir/$app.sig")"
	out=$(python3 "$HERE/cor213_sigterm.py" check --flow "$dir/$app.flow" --prefix "$app-$vhost" --watch "$dir/$app.pw" --pod "$vpod" --sigfile "$dir/$app.sig" --events "$dir/$app.ev" --name "$vname" --t0 "$t0" --controls 2>>"$LOG")
	printf '%s\n' "$out" >"$dir/$app.check"
	while read -r line; do log "COR-213 $line"; printf 'ROW %s\n' "$line"; done <<<"$out"
	for k in sigline draining gone norequest; do
		line=$(printf '%s\n' "$out" | grep "^COND $k ")
		[ "$(printf '%s' "$line" | awk '{print $3}')" = 1 ] && ok=1 || ok=0
		case $k in
		sigline) h1="the file on the volume of the victim pod (slot $vord of $app on $vm) holds the sigterm line" ;;
		draining) h1="the pod reports draining before its SIGTERM" ;;
		gone) h1="its container is gone within 10 s of the scale-down" ;;
		norequest) h1="no request after the line's time was answered by that pod (20 requests per second through m2's ingress, the answer names the pod)" ;;
		esac
		verdict COR-213 "$ok" "(11) scale down by 1 ($app 3 -> 2), the pod that traps SIGTERM and exits 3 s later: $h1: ${line#COND $k ? }"
	done
	k15=$(printf '%s\n' "$out" | grep '^INFO' | cut -c6-)
	note COR-213 "(11) run 1 detail: $k15; the stop command was sent at T0 = $t0 ms and returned at T1 = $((t1 - t0)) ms after T0"
	line=$(printf '%s\n' "$out" | grep '^CONTROL sigkill_at_once')
	case $line in *failed=*sigline*) ok=1 ;; *) ok=0 ;; esac
	verdict COR-213 "$ok" "(11) negative control, in the step: the same check on the same history with the sigterm line removed (what a daemon that sends SIGKILL at once leaves in the file) fails on the sigterm-line condition: ${line#CONTROL }"
	line=$(printf '%s\n' "$out" | grep '^CONTROL line_5s_early')
	case $line in *failed=*norequest*) ok=1 ;; *) ok=0 ;; esac
	verdict COR-213 "$ok" "(11) control of the request condition: the same history with the line's time moved 5 s earlier fails on the no-request condition, so that condition is not vacuous: ${line#CONTROL }"
	# surviving pods: no failed request through the whole run
	n=$(awk '$5 != 200 {n++} END {print n + 0}' "$dir/$app.flow")
	note COR-213 "(11) requests of the run: $(wc -l <"$dir/$app.flow") sent, $n not answered 200; answers per pod: $(awk '{print $8}' "$dir/$app.flow" | sort | uniq -c | sort -rn | head -4 | tr '\n' ' ')"
	nca_q app remove $app >>"$LOG" 2>&1
	app_gone() { [ -z "$(ctn_ids "$1")" ]; }
	wait_until 90 "$app's containers gone" app_gone $app
	# ── the app that ignores SIGTERM: 5 times
	app=sgi
	sgt_deploy $app ignore 3 150 || { fail COR-213 "deploy of $app failed"; return 1; }
	local good=0 lines=""
	for i in 1 2 3 4 5; do
		sgt_before $app "$dir/$app.before"
		victim=$(sort -k4,4n "$dir/$app.before" | tail -n 1)
		read -r vm vcid vname vord vhost vip vpod vsrc <<<"$victim"
		nd=$(ev_ndestroy "$vm" "$vname")
		t0=$(mono_ms)
		sgt_deploy $app ignore 2 ""
		t1=$(mono_ms)
		wait_until 90 "$vname destroyed" ev_destroyed "$vm" "$vname" "$nd"
		mx "$vm" cat /root/ev.log </dev/null >"$dir/$app.$i.ev"
		out=$(python3 "$HERE/cor213_sigterm.py" ignore --events "$dir/$app.$i.ev" --name "$vname" --t0 "$t0" --t1 "$t1" 2>>"$LOG")
		rc=$?
		printf '%s\n' "$out" >"$dir/$app.$i.check"
		[ "$rc" = 0 ] && good=$((good + 1))
		gone=$(printf '%s\n' "$out" | sed -n 's/^DESTROY //p')
		lines="$lines run $i: gone $gone, $(printf '%s\n' "$out" | grep 'SIGKILL_AFTER' | cut -d' ' -f2-) after SIGTERM;"
		log "COR-213 ignore run $i ($vname): $(printf '%s' "$out" | tr '\n' ' ')"
		sgt_deploy $app ignore 3 150
	done
	[ "$good" = 5 ] && ok=1 || ok=0
	verdict COR-213 "$ok" "(11) an app that ignores SIGTERM ($app, 3 -> 2 pods): the container is gone between 28 s after the scale-down command returned and 45 s after it was sent, $good of 5 times:$lines"
	nca_q app remove $app >>"$LOG" 2>&1
	note COR-213 "(11) not shown here: the 10-run table of the first sentences (blockers2.sh SIGNALS); this step is the scale-down cause only; the controls are made on the real history of run 1 (a daemon that sends SIGKILL at once cannot be built here)"
	return 0
}

# ── COR212HOLD: item (2) as one run ──────────────────────────────────────────────────────────

step_cor212hold() {
	local ok m cid host pip pod ip2 started started2 pst pst2 cid2 t_a t_end t_b k s n_dns bad_dns dns want others all ids_now live0 live1 rdy0 rdy1 got n_cont bad_cont
	local app=api
	app_nw $app 3 "$(ctl_cmd $app)" --route "$app.z2.test" --health /cgi-bin/h >/dev/null 2>&1
	wait_until 150 "$app ready x3" app_ready $app 3 || { fail COR-212 "$app has not 3 ready pods"; return 1; }
	ip2=$(ip_of m2)
	wait_until 60 "$app via m2" curl -fsS -m 3 -o /dev/null -H "Host: $app.z2.test" "http://$ip2/" || { fail COR-212 "$app.z2.test does not answer through m2"; return 1; }
	ensure_dq || { fail COR-212 "the query pod dq did not start"; return 1; }
	sleep 20
	read -r m cid < <(ctn_ids $app | sed -n 1p)
	host=$(mx "$m" docker exec "$cid" hostname </dev/null)
	pip=$(ctn_ip "$m" "$cid")
	pod=$(pod_id_by_ip $app "$pip")
	all=$(pod_addrs $app | paste -sd' ')
	others=$(pod_addrs $app | grep -vx "$pip" | paste -sd' ')
	started=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	pst=$(mx "$m" docker exec "$cid" sh -c 'cut -d" " -f22 /proc/1/stat' </dev/null)
	[ -n "$pod" ] && [ "$(printf '%s\n' $all | grep -c .)" = 3 ] && [ -n "$started" ] && [ -n "$pst" ] && ok=1 || ok=0
	verdict COR-212 "$ok" "precondition: $app has 3 ready pods behind $app.z2.test; the pod under test is $pod ($pip, container $cid on $m, hostname $host, StartedAt $started, process 1 start tick $pst); api.internal answers $all"
	stream_start $app "$ip2" "$app.z2.test"
	watch_start $app $app 480 1
	sleep 10
	t_a=$(mono_ms)
	n=$(awk -v h="$app-$host" -v hi="$t_a" '$1 <= hi && index($8, h) == 1 {n++} END {print n + 0}' "$WORK/$app.flow")
	rdy0=$(mx "$m" docker exec "$cid" grep -c 'probe=ready' /tmp/probe.log </dev/null)
	live0=$(mx "$m" docker exec "$cid" grep -c 'probe=live' /tmp/probe.log </dev/null)
	[ "$n" -ge 30 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "precondition: before the toggle the pod answered $n of the first requests (20 per second over 3 pods; want at least 30 in 10 s)"
	# the toggle: ready 503 / live 200 (live is never touched), held for 5 minutes of real time
	mx "$m" docker exec "$cid" sh -c 'echo 503 > /tmp/ready' </dev/null
	n_dns=0
	bad_dns=0
	n_cont=0
	bad_cont=0
	for k in $(seq 1 12); do
		until_ms $((t_a + 25000 * k))
		got=$(mx "$DQM" docker exec "$DQC" sh -c 'getent ahostsv4 api.internal | awk "{print \$1}" | sort -u | tr "\n" " "' </dev/null 2>/dev/null)
		got=${got% }
		n_dns=$((n_dns + 1))
		[ "$got" = "$others" ] || { bad_dns=$((bad_dns + 1)); log "COR-212 dns sample $k at +$((($(mono_ms) - t_a) / 1000)) s: '$got' (want '$others')"; }
		ids_now=$(ctn_ids $app | awk '{print $2}' | paste -sd' ')
		started2=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
		pst2=$(mx "$m" docker exec "$cid" sh -c 'cut -d" " -f22 /proc/1/stat' </dev/null)
		n_cont=$((n_cont + 1))
		case " $ids_now " in *" $cid "*) ;; *) bad_cont=$((bad_cont + 1)) ;; esac
		[ "$started2" = "$started" ] && [ "$pst2" = "$pst" ] || bad_cont=$((bad_cont + 1))
	done
	until_ms $((t_a + 300000))
	t_end=$(mono_ms)
	cid2=$(ctn_ids $app | awk -v c="$cid" '$2 == c {print $2}')
	started2=$(mx "$m" docker inspect -f '{{.State.StartedAt}}' "$cid" </dev/null)
	pst2=$(mx "$m" docker exec "$cid" sh -c 'cut -d" " -f22 /proc/1/stat' </dev/null)
	rdy1=$(mx "$m" docker exec "$cid" grep -c 'probe=ready' /tmp/probe.log </dev/null)
	live1=$(mx "$m" docker exec "$cid" grep -c 'probe=live' /tmp/probe.log </dev/null)
	# toggled back
	mx "$m" docker exec "$cid" sh -c 'echo 200 > /tmp/ready' </dev/null
	t_b=$(mono_ms)
	sleep 45
	stream_stop $app
	watch_stop $app
	cp "$WORK/$app.flow" "$WORK/$app.hold.flow"
	cp "$WORK/$app.pw" "$WORK/$app.hold.pw"
	# (2) 0 requests after 20 s
	local early late others_n
	early=$(awk -v h="$app-$host" -v lo="$t_a" -v hi=$((t_a + 20000)) '$1 >= lo && $1 <= hi && index($8, h) == 1 {n++} END {print n + 0}' "$WORK/$app.flow")
	late=$(awk -v h="$app-$host" -v lo=$((t_a + 20000)) -v hi="$t_b" '$1 >= lo && $1 < hi && index($8, h) == 1 {n++} END {print n + 0}' "$WORK/$app.flow")
	others_n=$(awk -v h="$app-$host" -v lo=$((t_a + 20000)) -v hi="$t_b" '$1 >= lo && $1 < hi && index($8, h) != 1 && $5 == 200 {n++} END {print n + 0}' "$WORK/$app.flow")
	[ "$late" = 0 ] && [ "$others_n" -ge 4000 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) ready 503 / live 200 on $pod for $(((t_end - t_a) / 1000)) s of real time: requests (20 per second through m2's ingress) answered by it: $early in the first 20 s, $late after 20 s (want 0); the other two pods answered $others_n requests with 200 in that time (not vacuous)"
	[ "$bad_dns" = 0 ] && [ "$n_dns" = 12 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) api.internal, asked from another pod ($DQC) every 25 s from 25 s to 300 s ($n_dns answers): $((n_dns - bad_dns)) of them were exactly the other two pods' addresses ($others) and none held the toggled pod's $pip"
	s=$(python3 "$HERE/cor212_hold.py" "$WORK/$app.hold.pw" "$pod" $((t_a + 20000)) "$t_end")
	[ "$(printf '%s' "$s" | tr ' ' '\n' | sed -n 's/^n=//p')" -ge 250 ] && [ "$(printf '%s' "$s" | tr ' ' '\n' | sed -n 's/^ready2=//p')" = "$(printf '%s' "$s" | tr ' ' '\n' | sed -n 's/^n=//p')" ] &&
		[ "$(printf '%s' "$s" | tr ' ' '\n' | sed -n 's/^notready=//p')" = "$(printf '%s' "$s" | tr ' ' '\n' | sed -n 's/^n=//p')" ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) AppStatus.ready_pods == 2 and the pod listed with ready false in every one of the 1 s readings from 20 s to 300 s ($s)"
	[ -n "$cid2" ] && [ "$started2" = "$started" ] && [ "$pst2" = "$pst" ] && [ "$bad_cont" = 0 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) its container id ($cid) is still listed after $(((t_end - t_a) / 1000)) s, its container StartedAt ($started2, at the start $started) and the start tick of its process 1 ($pst2, at the start $pst) are unchanged, and the $n_cont samples taken every 25 s agreed ($bad_cont differed)"
	[ $((live1 - live0)) -ge 25 ] && [ $((rdy1 - rdy0)) -ge 50 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) the daemon kept probing during the hold: the pod's own probe log gained $((rdy1 - rdy0)) ready probes (5 s cadence: about 60) and $((live1 - live0)) live probes (10 s cadence: about 30), all of which answered live 200, so the live probe had no reason to restart it"
	local tr fr
	tr=$(awk -v h="$app-$host" -v lo="$t_b" '$1 >= lo && index($8, h) == 1 {print $1 - lo; exit}' "$WORK/$app.hold.flow")
	fr=$(python3 "$HERE/cor212_hold.py" "$WORK/$app.hold.pw" "$pod" "$t_b" $((t_b + 45000)) | sed -n 's/.* first_ready=//p')
	[ -n "$tr" ] && [ "$tr" -le 30000 ] && ok=1 || ok=0
	verdict COR-212 "$ok" "(2) toggled back (ready 200): the pod answers a request again ${tr:-never} ms later (want within 30000 ms); the pod list read it ready ${fr} ms after the change"
	note COR-212 "(2) the rest of the record's items are in blockers3.sh COR212X and COR212C; the in-process negative control is in v2_runtime.rs; this run is item (2) only, on 3 pods, from one run"
	nca_q app remove $app >>"$LOG" 2>&1
	nca_q app remove dq >>"$LOG" 2>&1
	DQC=""
	return 0
}

# ── COR301CPU ────────────────────────────────────────────────────────────────────────────────

step_cor301cpu() {
	local ok t_dep t_up t_stop m cid out line n=0 max=6 app=cpu1 t_end
	sdk_py 'import os
from nabedra_container_apps import App, Autoscale, Cluster, PodSpec
cmd = "touch /tmp/load; mkdir -p /www; echo ok > /www/index.html; httpd -f -p 8080 -h /www & while [ -e /tmp/load ]; do :; done; while :; do sleep 3600; done"
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    app = App("cpu1", pod_spec=PodSpec("busybox:stable", cpu=0.25, memory="64Mi", command=["sh", "-c", cmd], health="/"),
              scale=Autoscale(min=1, max=6, scale_up_cooldown="30s", scale_down_cooldown="30s"))
    d = c.apps.deploy(app)
    print("deployed", d.action, d.revision)' >>"$LOG" 2>&1 || { fail COR-301 "the SDK deploy of the autoscaled app failed"; return 1; }
	t_dep=$(mono_ms)
	watch_start $app $app 1200 3
	# the load phase: until the count has been at max with all pods ready for 90 s
	local deadline=$((t_dep + 420000)) seen_max=""
	while [ "$(mono_ms)" -lt "$deadline" ]; do
		if [ "$(app_field $app desired_pods)" = "$max" ] && [ "$(app_field $app ready_pods)" = "$max" ]; then seen_max=$(mono_ms); break; fi
		sleep 3
	done
	[ -n "$seen_max" ] || { log "COR-301: $app did not reach $max ready pods within 420 s"; }
	[ -n "$seen_max" ] && until_ms $((seen_max + 90000))
	t_stop=$(mono_ms)
	for m in m1 m2 m3; do
		ctns_on "$m" | awk 'index($2, "cpu1/") == 1 {print $1}' | while read -r cid; do mx "$m" docker exec "$cid" rm -f /tmp/load </dev/null; done
	done
	log "COR-301: load stopped at $t_stop (deploy at $t_dep)"
	# the idle phase: until the count is min and has held for 60 s, at most 420 s
	deadline=$((t_stop + 420000))
	local seen_min=""
	while [ "$(mono_ms)" -lt "$deadline" ]; do
		if [ "$(app_field $app desired_pods)" = 1 ]; then seen_min=$(mono_ms); break; fi
		sleep 3
	done
	[ -n "$seen_min" ] && until_ms $((seen_min + 60000))
	t_end=$(mono_ms)
	watch_stop $app
	cp "$WORK/$app.pw" "$WORK/cor301.pw"
	out=$(python3 "$HERE/cor301_cpu.py" "$WORK/cor301.pw" 0.25 70 1 "$max" "$t_stop" 30 60 2>>"$LOG")
	rc=$?
	printf '%s\n' "$out" >"$WORK/cor301.check"
	while read -r line; do log "COR-301 $line"; printf 'ROW %s\n' "$line"; done <<<"$out"
	[ "$rc" = 0 ] && ok=1 || ok=0
	verdict COR-301 "$ok" "live CPU run: an app with a 0.25-core request and a busy loop in each pod, Autoscale(min=1, max=$max, scale_up_cooldown 30 s, scale_down_cooldown 30 s) with the default CPU rule (target 70): every committed count equals the oracle ceil(n x measured mean / 0.70) clamped to 1..$max from the pods' CPU samples, each step within 60 s (two 15 s evaluation intervals plus the 30 s cooldown) of the one before, at $max pods under load; after the load stops the count returns to 1; $(printf '%s\n' "$out" | grep -c '^STEP') steps; $(printf '%s\n' "$out" | tail -n 1)"
	note COR-301 "the timeline and the per-step oracle are in the ROW lines above and in $WORK/cor301.check; the samples are $WORK/cor301.pw; not shown here: the in-process decision table, the floor-versus-ceil control, the memory rule (blockers3.sh COR301)"
	nca_q app remove $app >>"$LOG" 2>&1
	return 0
}

main() {
	local t_start
	t_start=$(date +%s)
	if [ "$MODE" = --attach ]; then
		[ -s "$KEY_FILE" ] || { echo "no $KEY_FILE: --attach needs the work directory of the run that started the machines" >&2; exit 2; }
		docker inspect "$(ctr client)" >/dev/null 2>&1 || start_client4 || { fail SETUP "the client container could not be started"; return 1; }
	else
		setup4 || { fail SETUP "the machines could not be started and enrolled"; echo "DONE $BLK_FAIL failed"; return 1; }
	fi
	setup_auth
	log "daemon source $(git -C "$ROOT" rev-parse HEAD)"
	blk EDGE203 step_edge203
	blk COR213 step_cor213
	blk COR212HOLD step_cor212hold
	blk COR301CPU step_cor301cpu
	echo "DONE $BLK_FAIL failed, $((($(date +%s) - t_start) / 60)) min, log $LOG"
	return "$BLK_FAIL"
}
main
