#!/usr/bin/env bash
# collect-service.sh RUN_DIR: what systemd says of nca.service in each machine, and the processes of its cgroup.
set -u
W=${1:?run dir}; P=${LIVE_PREFIX:-nca-bl-cor005}
: >"$W/service-end.txt"
for m in m1 m2 m3 m4; do
	{
		echo "== $m $(date -u +%T)"
		docker exec "$P-$m" systemctl show nca -p NRestarts -p MainPID -p ExecMainStartTimestamp -p ControlGroup -p ActiveState -p KillMode
		echo "processes in the cgroup of nca.service (pid, command line):"
		docker exec "$P-$m" sh -c 'for p in $(cat /sys/fs/cgroup/system.slice/nca.service/cgroup.procs); do echo "$p $(tr "\0" " " </proc/$p/cmdline)"; done'
		echo "mappings of the daemon naming python:"
		docker exec "$P-$m" sh -c 'p=$(systemctl show nca -p MainPID --value); echo "$(grep -ci python /proc/$p/maps) of $(grep -c . /proc/$p/maps) mappings; exe $(readlink /proc/$p/exe)"'
	} >>"$W/service-end.txt" 2>&1
done
