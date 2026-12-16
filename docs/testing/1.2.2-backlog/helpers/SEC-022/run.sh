#!/usr/bin/env bash
# SEC-022 live run. Usage: run.sh main | mut     (cluster up: live prepare && live enroll)
#   main  the product (~/nca123/rel/nca-e7c08286): controls, local socket, remote context, SDK, refusals,
#         help texts, shell history, then the logs of every machine.
#   mut   the negative control: the same observers and loops on a CLI that, besides doing its work, starts
#         /bin/true with the value as argument and in the environment (cli-child-leak.patch, built by
#         `mutant`) and on a copy of the SDK that also puts the value in the query string.
# Everything with a value stays in $LIVE_WORK/sec022/<group>/ (outside the repository, mode 700). Needs
# sudo for bpftrace and the sampler (root reads every /proc/<pid>), strace, gcc-built sampler in $LIVE_WORK.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec022} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
G=${1:?main or mut}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LIVE=$HOME/nca123/bin/live
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export W=$LIVE_WORK/sec022/$G
export NCA_HOST_BIN=$HOME/nca123/rel/nca-e7c08286
[ "$G" = mut ] && NCA_HOST_BIN=$HOME/nca123/rel/mut-SEC-022
export NCA_HOST_BIN
SUBNET=$LIVE_SUBNET_PREFIX
M1=$LIVE_PREFIX-m1
IMG=$SUBNET.29:5000/live/busybox:stable
umask 077
rm -rf "$W"
mkdir -p "$W/out" "$W/logs" "$W/sampler" "$W/home"
mark() { echo "$1 $EPOCHREALTIME" >>"$W/marks"; }
{
	echo "group $G"; date -u +%FT%TZ
	echo "load $(cut -d' ' -f1-3 /proc/loadavg)  procs $(ls /proc | grep -c '^[0-9]')"
	echo "binary $(sha256sum "$NCA_HOST_BIN" | cut -c1-16)  $("$NCA_HOST_BIN" --version)"
	echo "kernel $(uname -r)  bpftrace $(bpftrace --version)  $(strace -V | head -1)"
	echo "clock real $(python3 -c 'import time;print(time.time_ns(), time.monotonic_ns())')"
} >"$W/baseline.txt"

# Values, context, containers' ids for the sampler's scope.
python3 "$HERE/gen.py" "$W"
$LIVE key | HOME="$W/home" "$NCA_HOST_BIN" context add remote --endpoint "https://$SUBNET.12:7400" --api-key-stdin >"$W/out/context-add.txt" 2>&1
HOME="$W/home" "$NCA_HOST_BIN" --json --context remote cluster status >"$W/out/cluster-status.json" 2>&1 || true
SCOPES=$(docker inspect -f '{{.Id}}' "$LIVE_PREFIX"-m1 "$LIVE_PREFIX"-m2 "$LIVE_PREFIX"-m3 "$LIVE_PREFIX"-m4 "$LIVE_PREFIX"-client | tr '\n' ' ')
if [ "$G" = mut ]; then
	docker cp "$NCA_HOST_BIN" "$M1:/usr/local/bin/nca-mut"
	export LOCAL_BIN=/usr/local/bin/nca-mut
	rm -rf "$W/sdksrc"; cp -rL "$HOME/nca123/${LIVE_CLONE}/sdk/python/src" "$W/sdksrc"
	sed -i 's/write="repeatable", redact=\[secret\])/write="repeatable", redact=[secret], query={"value": secret})/' "$W/sdksrc/nabedra_container_apps/_secrets.py"
	diff -u "$HOME/nca123/${LIVE_CLONE}/sdk/python/src/nabedra_container_apps/_secrets.py" "$W/sdksrc/nabedra_container_apps/_secrets.py" >"$W/out/sdk-mutant.diff"
	docker exec "$LIVE_PREFIX-client" rm -rf /tmp/sdk-mut
	docker cp "$W/sdksrc" "$LIVE_PREFIX-client:/tmp/sdk-mut"
fi

# Observers: the complete one (every execve of the kernel) and the sampler.
cp "$HERE/exectrace.bt" "$W/exectrace.bt"
# The trace runs with real-time priority and large per-CPU buffers: on a loaded machine a slow reader loses events.
sudo -n chrt -f 20 env BPFTRACE_MAX_STRLEN=1024 BPFTRACE_PERF_RB_PAGES=2048 bpftrace "$W/exectrace.bt" >"$W/exec.out" 2>"$W/exec.err" &
# shellcheck disable=SC2086
sudo -n nice -n -5 "$LIVE_WORK/sampler" "$W/needles" "$W/stop" "$W/sampler" 8 1500 $SCOPES &
for _ in $(seq 1 100); do grep -q Attached "$W/exec.err" 2>/dev/null && grep -q START "$W/sampler/hits.log" 2>/dev/null && break; sleep 0.2; done
sleep 2   # idle sampling before the first command
mark observers-ready
declare -A V
while read -r k v; do V[$k]=$v; done <"$W/needles"

if [ "$G" = main ]; then
	# Control: a value as an argument of an external /bin/echo (100 times from this host, 20 times inside m1),
	# as an environment variable of an external /bin/true (100 times), as a journal line and as a container log.
	mark control-start
	for _ in $(seq 1 100); do /bin/echo "${V[C1]}" >/dev/null; done
	for _ in $(seq 1 20); do docker exec "$M1" /bin/echo "${V[C2]}" >/dev/null; done
	for _ in $(seq 1 100); do C3="${V[C3]}" /bin/true; done
	docker exec "$M1" logger -t sec022-control "${V[CJ]}"
	docker exec "$M1" docker run --name sec022-ctl "$IMG" echo "${V[CD]}" >/dev/null
	mark control-end
fi

mark local-start
strace -f -v -s 8192 -e trace=execve,execveat -o "$W/strace-local.out" bash "$HERE/loop.sh" local
mark local-end
mark remote-start
HOME="$W/home" strace -f -v -s 8192 -e trace=execve,execveat -o "$W/strace-remote.out" bash "$HERE/loop.sh" remote
mark remote-end

mark sdk-start
if [ "$G" = main ]; then
	{ python3 "$HERE/gen.py" values "$W" D; cat "$HERE/sdk_client.py"; } | $LIVE client m2 python3 - >"$W/out/sdk-report.json" 2>"$W/out/sdk.err"
else
	{ python3 "$HERE/gen.py" values "$W" M; cat "$HERE/sdk_client.py"; } |
		NCA_API_KEY=$($LIVE key) timeout 300 docker exec -i -e PYTHONPATH=/tmp/sdk-mut -e "NCA_ENDPOINT=https://$SUBNET.12:7400" -e NCA_API_KEY "$LIVE_PREFIX-client" python3 - >"$W/out/sdk-report.json" 2>"$W/out/sdk.err"
fi
mark sdk-end

if [ "$G" = main ]; then
	mark refuse-start
	HOME="$W/home" bash "$HERE/refuse.sh"
	mark refuse-end
	HOME="$W/home" bash "$HERE/help.sh"
	mark history-start
	HOME="$W/home" python3 "$HERE/history.py" "$W" remote "$W/home" >"$W/out/history-remote.json" 2>"$W/out/history-remote.err"
	python3 "$HERE/history.py" "$W" local >"$W/out/history-local.json" 2>"$W/out/history-local.err"
	mark history-end
	# What the daemon holds for the names used: list (metadata only) from both entrances.
	HOME="$W/home" "$NCA_HOST_BIN" --json --context remote secret list >"$W/out/secret-list-remote.json" 2>&1
	docker exec "$M1" nca --json secret list >"$W/out/secret-list-local.json" 2>&1
	# Where the value travels: the local socket and the admin API.
	docker exec "$M1" stat -c '%U:%G %a %F %n' /run/nca/nca.sock >"$W/out/socket-mode.txt" 2>&1
	{ echo "plain http to the admin API:"; curl -sS --max-time 5 -i "http://$SUBNET.12:7400/v3/info" 2>&1 | head -3 | cut -c1-120; } >"$W/out/plain-http.txt" 2>&1
fi
sleep 2
mark observers-stop
touch "$W/stop"
for _ in $(seq 1 50); do grep -q '^END' "$W/sampler/hits.log" 2>/dev/null && break; sleep 0.2; done
sudo -n pkill -INT -f "bpftrace $W/exectrace.bt"
sleep 1
sudo -n chown -R "$(id -u):$(id -g)" "$W"
sleep 2
wait

# Logs of every machine: the journal of the host-side daemons, the logs of the inner containers (ingress included),
# the machine containers' console and /var/log. Searched afterwards by analyze.py.
for n in 1 2 3 4; do
	c=$LIVE_PREFIX-m$n
	docker exec "$c" journalctl --no-pager -o short-iso >"$W/logs/journal-m$n.txt" 2>&1
	docker exec "$c" sh -c 'for i in $(docker ps -aq); do echo "=== $i $(docker inspect -f "{{.Name}} {{.Config.Image}}" $i)"; docker logs $i 2>&1; done' >"$W/logs/containers-m$n.txt" 2>&1
	docker exec "$c" sh -c 'find /var/log -type f ! -path "*/journal/*" -exec sh -c "echo === {}; cat {}" \;' >"$W/logs/varlog-m$n.txt" 2>&1
	docker logs "$c" >"$W/logs/console-m$n.txt" 2>&1
done
docker exec "$M1" docker rm -f sec022-ctl >/dev/null 2>&1
echo "run $G done: load $(cut -d' ' -f1-3 /proc/loadavg)" | tee -a "$W/baseline.txt"
