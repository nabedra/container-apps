#!/usr/bin/env bash
# Re-test of decision 50 on real Docker machines: a daemon restart does not touch the data plane.
# Four machines (m1 init and ingress, m2 controller and ingress, m3 worker, m4 controller and ingress)
# serve a multi-pod app (web, 3 pods), four one-pod apps (solo1 on m1, solo10 on m2, solo11 on the worker
# m3, solo12 on m4; fillers make the packing scheduler spread them) and a two-pod nginx app (site). A request stream (request_stream.py: a new TCP connection per request, 10 per second per
# ingress machine and host, 3 s time-out) goes through EVERY ingress machine, also the machine of the
# victim, while one daemon is killed or stopped and started. Requirement: zero failed requests
# through every machine whose ingress container is running.
#
#   restart_retest.sh up          start the four machines, enrol them, deploy the apps
#   restart_retest.sh run         the seven scenarios (SCENARIOS="leader-kill follower-kill ..." picks some)
#   restart_retest.sh down        tear down everything of this script (containers, network, volumes, image)
#   restart_retest.sh all         up, run, down
#
# One line per scenario and ingress machine on stdout:
#   RESULT <scenario> victim=<m> via=<m>: <failed> failed, <slow> slower than 1 s, of <total>
# and, below them, every failed or slow request with its time relative to the action.
# Environment: NCA_BIN (default daemon/target/release/nca), LIVE_PREFIX (nca-w1), LIVE_SUBNET_PREFIX
# (172.31.221), WORK (output directory), SAMPLE=0 switches the network sampler off.
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-w1}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.221}
export LIVE_MACHINES=4
export LIVE_CPUS=2
export LIVE_MEMORY=${LIVE_MEMORY:-2g}
WORK=${WORK:-$ROOT/target/live/restart}
LOG=$WORK/live.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
export NCA_BIN
mkdir -p "$WORK"
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
KEY_FILE=$WORK/api_key
MIB=1048576
INGRESS_MACHINES="m1 m2 m4"
SAMPLE=${SAMPLE:-1}

machines_ready() { nca_q machines | python3 "$HERE/lj.py" machines-ready "$1"; }
nca_q() {
	local m
	for m in m1 m2 m4; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1; then nca_on "$m" "$@"; return; fi
	done
	return 1
}

join() { # M ROLE FLAGS
	local m=$1 role=$2 out tok label=()
	shift 2
	[ "$role" = worker ] && label=(--label live=worker)
	out=$(nca_on m1 machine invite --role "$role" "${label[@]}") || return 1
	tok=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$tok" | MX_TIMEOUT=180 nca_on "$m" join --peer "$(ip_of m1):7400" --token-stdin \
		--advertise "$(ip_of "$m"):7400" "$@" >>"$LOG"
}

busy() { # ID SCALE DOMAIN
	cat <<EOF
{"id": "$1", "pod_spec": {"image": "busybox:stable", "port": 8080, "cpu": 0.05, "memory": $((48 * MIB)),
 "env": {}, "command": ["sh", "-c", "mkdir -p /www && echo $1-\$(hostname) > /www/index.html && exec httpd -f -p 8080 -h /www"],
 "health": "/"}, "scale": $2, "routes": [{"domain": "$3", "path": "/", "https": false}],
 "volumes": {}, "labels": {}, "handlers": []}
EOF
}
site() { # IMAGE
	cat <<EOF
{"id": "site", "pod_spec": {"image": "$1", "port": 80, "cpu": 0.05, "memory": $((48 * MIB)),
 "env": {}, "command": null, "health": "/"}, "scale": 2,
 "routes": [{"domain": "site.rt.test", "path": "/", "https": false}],
 "volumes": {}, "labels": {}, "handlers": []}
EOF
}
deploy() { # NAME (json on stdin)
	mx m1 sh -c "cat > /tmp/$1.json" && MX_TIMEOUT=360 nca_on m1 app deploy -f "/tmp/$1.json" --wait 300s >>"$LOG"
}

cmd_up() {
	: >"$LOG"
	echo "disk: $(df -h /mnt/c | tail -1)"
	echo "mem: $(free -g | awk '/Mem:/ {print $7 " GB available"}')"
	teardown
	build_machine_image || { echo "image build failed"; return 1; }
	pull_and_save_images || { echo "pull/save failed"; return 1; }
	start_machines || { echo "start failed"; return 1; }
	prepare_machines || { echo "prepare failed"; return 1; }
	rm -f "$WORK/images.tar"
	local m out
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 || { echo "install $m failed"; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || return 1
	done
	out=$(MX_TIMEOUT=180 nca_on m1 init --name rt --advertise "$(ip_of m1):7400") || { echo "init failed"; return 1; }
	(umask 077 && printf '%s' "$out" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE")
	join m2 controller --ingress || { echo "join m2 failed"; return 1; }
	join m3 worker || { echo "join m3 failed"; return 1; }
	join m4 controller --ingress || { echo "join m4 failed"; return 1; }
	wait_until 180 "4 active" machines_ready 4 || { echo "machines not active"; return 1; }
	busy web 3 web.rt.test | deploy web || echo "web deploy failed"
	site nginx:stable-alpine | deploy site || echo "site deploy failed"
	spread_solos
	show_cluster
	echo "cluster up"
}

# spread_solos: the scheduler packs, so every one-pod app lands on m1. A filler app (cpu only) fills each
# machine in turn so that the next one-pod app goes to the next machine: solo1 on m1, solo10 on m2,
# solo11 on m3 (the worker), solo12 on m4.
spread_solos() {
	filler() { # ID CPU
		python3 "$HERE/mkapp.py" "$1" --cpu "$2" --mem 48 --health / --cmd 'mkdir -p /www && echo ok > /www/index.html && exec httpd -f -p 8080 -h /www' |
			mx m1 sh -c "cat > /tmp/$1.json" && MX_TIMEOUT=200 nca_on m1 app deploy -f "/tmp/$1.json" --wait 150s >>"$LOG"
	}
	busy solo1 1 solo1.rt.test | deploy solo1 || echo "solo1 deploy failed"
	filler fill1 1.19 || echo "fill1 failed"
	busy solo10 1 solo10.rt.test | deploy solo10 || echo "solo10 deploy failed"
	filler fill2 1.6 || echo "fill2 failed"
	busy solo11 1 solo11.rt.test | deploy solo11 || echo "solo11 deploy failed"
	filler fill3 1.65 || echo "fill3 failed"
	busy solo12 1 solo12.rt.test | deploy solo12 || echo "solo12 deploy failed"
}

cmd_down() {
	teardown
	docker image ls --format '{{.Repository}}:{{.Tag}}' | grep "^${LIVE_PREFIX}-" | xargs -r docker rmi -f >/dev/null 2>&1
	rm -f "$WORK/images.tar"
	echo "left:"
	docker ps -a --format '{{.Names}}' | grep -E "^${LIVE_PREFIX}-" || echo "  no ${LIVE_PREFIX} containers"
	docker network ls --format '{{.Name}}' | grep -E "^${LIVE_PREFIX}-" || echo "  no ${LIVE_PREFIX} networks"
	docker volume ls --format '{{.Name}}' | grep -E "^${LIVE_PREFIX}-" || echo "  no ${LIVE_PREFIX} volumes"
	docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -E "^${LIVE_PREFIX}-" || echo "  no ${LIVE_PREFIX} images"
}

# name_of_id ID: m1..m4 from the machine's advertise address.
name_of_id() {
	nca_q machines | python3 -c '
import json, sys
for m in json.load(sys.stdin)["items"]:
    if m["id"] == sys.argv[1]:
        print("m%d" % (int(m["address"].split(":")[0].split(".")[-1]) - 10))' "$1"
}
leader_name() { name_of_id "$(nca_q cluster status | python3 "$HERE/lj.py" get leader_id)"; }
# voter_names: the controllers that are voters, one per line.
voter_names() {
	local id
	for id in $(nca_q cluster status | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)["voter_ids"]))'); do name_of_id "$id"; done
}

show_cluster() {
	local a
	for a in web solo1 solo10 solo11 solo12 site; do
		printf '%s: ' "$a"
		nca_q app pods "$a" | python3 -c 'import json,sys; print(" ".join("%s:%s" % ((p.get("machine_id") or "-")[-4:], p.get("status")) for p in json.load(sys.stdin)["items"]))'
	done
	nca_q machines | python3 -c 'import json,sys; [print(m["id"][-4:], m.get("address"), m.get("role"), m.get("status"), "ingress" if m.get("ingress") else "") for m in json.load(sys.stdin)["items"]]'
	echo "leader: $(leader_name)"
}

all_ready() {
	local a n
	for a in web:3 solo1:1 solo10:1 solo11:1 solo12:1 site:2; do
		nca_q app status "${a%%:*}" | python3 "$HERE/lj.py" app-ready "${a##*:}" || return 1
	done
	machines_ready 4
}

# scenario NAME ACTION VICTIM [SECONDS]: ACTION kill9 | stop (stopped SECONDS, then started) | none
scenario() {
	local name=$1 action=$2 victim=$3 arg=${4:-30} d m ips="" t0 hosts
	d=$WORK/$name
	rm -rf "$d"
	mkdir -p "$d"
	for m in $INGRESS_MACHINES; do ips="$ips,$(ip_of "$m")"; done
	ips=${ips#,}
	hosts=web.rt.test,solo1.rt.test,solo10.rt.test,solo11.rt.test,solo12.rt.test,site.rt.test
	wait_until 180 "all apps ready before $name" all_ready || { echo "RESULT $name: not started, the cluster is not ready"; return 1; }
	sleep 5
	if [ "$SAMPLE" = 1 ]; then
		for m in "${MACHINES[@]}"; do
			docker cp "$HERE/net_sampler.sh" "$(ctr "$m")":/root/sampler.sh
			docker exec -d "$(ctr "$m")" bash -c "bash /root/sampler.sh > /root/sample.log 2>&1"
		done
	fi
	python3 "$HERE/request_stream.py" "$d/flow.log" "$ips" "$hosts" 3 &
	local flow=$!
	sleep 4
	t0=$(now_ms)
	echo "action $action $victim at $t0 (leader $(leader_name))" | tee "$d/action" >>"$LOG"
	case $action in
	kill9)
		mx "$victim" systemctl kill -s SIGKILL nca
		sleep 25
		;;
	stop)
		mx "$victim" nca stop >>"$LOG" 2>&1
		echo "stopped at $(now_ms)" >>"$d/action"
		sleep "$arg"
		echo "start at $(now_ms)" >>"$d/action"
		mx "$victim" nca start >>"$LOG" 2>&1
		sleep 25
		;;
	none) sleep "$arg" ;;
	esac
	touch "$d/flow.log.stop"
	wait "$flow"
	rm -f "$d/flow.log.stop"
	if [ "$SAMPLE" = 1 ]; then
		for m in "${MACHINES[@]}"; do mx "$m" touch /root/sample.stop; done
		sleep 1
		for m in "${MACHINES[@]}"; do mx "$m" cat /root/sample.log >"$d/sample-$m.log"; done
	fi
	for m in "${MACHINES[@]}"; do mx "$m" journalctl -u nca --since "-120s" -o short-unix --no-pager >"$d/journal-$m.log" 2>/dev/null; done
	summarize "$name" "$victim" "$d" "$t0"
}

summarize() { # NAME VICTIM DIR T0
	python3 - "$1" "$2" "$3" "$4" "$LIVE_SUBNET_PREFIX" <<'EOF'
import collections, sys
name, victim, d, t0, prefix = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]
names = {f"{prefix}.{10 + i}": f"m{i}" for i in range(1, 8)}
tot, fail, slow = collections.Counter(), collections.Counter(), collections.Counter()
lines = []
for l in open(d + "/flow.log"):
    s, e, ip, host, code, sec, err = l.split()
    m = names.get(ip, ip)
    tot[m] += 1
    if code != "200":
        fail[m] += 1
        lines.append("  FAIL start%+.2fs end%+.2fs via %s %s code %s %ss %s" % ((int(s) - t0) / 1000, (int(e) - t0) / 1000, m, host, code, sec, err))
    elif float(sec) > 1:
        slow[m] += 1
        lines.append("  SLOW start%+.2fs via %s %s %ss" % ((int(s) - t0) / 1000, m, host, sec))
for m in sorted(tot):
    print("RESULT %s victim=%s via=%s: %d failed, %d slower than 1 s, of %d" % (name, victim, m, fail[m], slow[m], tot[m]))
for l in lines[:60]:
    print(l)
EOF
}

# resolve_role ROLE: leader | follower (a voter that does not lead) | worker, as the cluster is now.
resolve_role() {
	local leader v
	case $1 in
	worker) echo m3 ;;
	leader) leader_name ;;
	follower)
		leader=$(leader_name)
		for v in $(voter_names); do [ "$v" != "$leader" ] && { echo "$v"; return; }; done
		;;
	esac
}

cmd_run() {
	local p victim
	show_cluster
	local plan=("leader-kill kill9 leader" "follower-kill kill9 follower" "worker-kill kill9 worker"
		"leader-stop30 stop leader 30" "follower-stop30 stop follower 30" "worker-stop30 stop worker 30")
	for p in "${plan[@]}"; do
		# shellcheck disable=SC2086
		set -- $p
		if [ -n "${SCENARIOS:-}" ] && ! printf ' %s ' "$SCENARIOS" | grep -q " $1 "; then continue; fi
		victim=$(resolve_role "$3") || { echo "no $3 found"; continue; }
		echo "--- scenario $1 (victim $victim, the $3)"
		scenario "$1" "$2" "$victim" "${4:-30}"
	done
}

case ${1:-} in
up) cmd_up ;;
run) cmd_run ;;
down) cmd_down ;;
all) cmd_up && cmd_run; cmd_down ;;
*) echo "usage: $0 up|run|down|all" >&2; exit 2 ;;
esac
