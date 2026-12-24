#!/usr/bin/env bash
# observe_cpu.sh OUT: every 30 s, the CPU cap and the throttling counters of app B's pods, read from the
# machine's cgroup tree (nothing runs inside a pod). It records; it decides nothing. Ends when killed.
out=${1:?usage: observe_cpu.sh OUT}
prefix=nca-l4
while :; do
    for m in m1 m2 m3 m4 m5 m6; do
        docker ps --format '{{.Names}}' | grep -qx "$prefix-$m" || continue
        now=$(date +%s)
        timeout 20 docker exec -i "$prefix-$m" bash -s 2>/dev/null <<'MACHINE' | sed "s/^/$now $m /" >>"$out"
docker ps --format '{{.ID}} {{.Label "nca.alloc"}}' 2>/dev/null | while read -r id alloc; do
    case $alloc in b/*) ;; *) continue ;; esac
    pid=$(docker inspect -f '{{.State.Pid}}' "$id") || continue
    cg=/sys/fs/cgroup$(sed -n 's/^0:://p' "/proc/$pid/cgroup")
    echo "$alloc $id cpu.max=$(tr ' ' / <"$cg/cpu.max") $(grep -E '^(nr_periods|nr_throttled|throttled_usec) ' "$cg/cpu.stat" | tr '\n' ' ')"
done
MACHINE
    done
    sleep 30
done
