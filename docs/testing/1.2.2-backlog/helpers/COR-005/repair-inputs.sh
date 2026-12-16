#!/usr/bin/env bash
# repair-inputs.sh RUN_DIR: rewrites machines.txt (PID namespace inode of each machine's init, which the first version of
# run.sh could not read without root) and cgroup-procs.txt (the first version took the cgroup of the wrong container) from the
# machines that are still up. The exec trace is not touched. Used once, for the run `main`, after it ended and before `live clean`.
set -u
W=${1:?run dir}; P=${LIVE_PREFIX:-nca-bl-cor005}
: >"$W/machines.txt.new"; : >"$W/cgroup-procs.txt.new"
for m in m1 m2 m3 m4; do
	pid=$(docker inspect -f '{{.State.Pid}}' "$P-$m"); id=$(docker inspect -f '{{.Id}}' "$P-$m")
	echo "$m $pid $(sudo -n readlink /proc/"$pid"/ns/pid | tr -dc 0-9) $id" >>"$W/machines.txt.new"
	cg=$(find /sys/fs/cgroup -path "*$id*/system.slice/nca.service/cgroup.procs" 2>/dev/null | head -1)
	echo "$m ${cg:-none}" >>"$W/cgroup-procs.txt.new"
	[ -n "$cg" ] && sed "s/^/$m /" "$cg" >>"$W/cgroup-procs.txt.new"
done
mv "$W/machines.txt" "$W/machines.txt.first"; mv "$W/machines.txt.new" "$W/machines.txt"
mv "$W/cgroup-procs.txt" "$W/cgroup-procs.txt.first"; mv "$W/cgroup-procs.txt.new" "$W/cgroup-procs.txt"
cat "$W/machines.txt" "$W/cgroup-procs.txt" | cut -c1-150
