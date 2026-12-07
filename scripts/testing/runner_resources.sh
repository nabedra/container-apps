#!/usr/bin/env bash
# Resource evidence for Linux runners. A controller can be absent at cgroup root.
set -euo pipefail

uname -srm
printf 'available_cpus=%s total_cpus=%s\n' "$(nproc)" "$(nproc --all)"
LC_ALL=C lscpu | awk -F: '$1 ~ /^(Architecture|CPU\(s\)|On-line CPU\(s\) list|Thread\(s\) per core|Core\(s\) per socket|Socket\(s\))$/'
awk '/^Cpus_allowed_list:/' /proc/self/status
cat /proc/self/cgroup
subgroup=$(awk -F: '$1 == "0" && $2 == "" {print $3; exit}' /proc/self/cgroup)
directory="/sys/fs/cgroup${subgroup%/}"
if [[ ! -d $directory ]]; then directory=/sys/fs/cgroup; fi
while :; do
    for limit in cpu.max cpuset.cpus.effective memory.max; do
        if [[ -r $directory/$limit ]]; then
            printf '%s: %s\n' "$directory/$limit" "$(cat "$directory/$limit")"
        fi
    done
    [[ $directory != /sys/fs/cgroup ]] || break
    directory=${directory%/*}
done
for file in /sys/fs/cgroup/{cpu,cpu,cpuacct}/cpu.cfs_{quota,period}_us; do
    if [[ -r $file ]]; then printf '%s: %s\n' "$file" "$(cat "$file")"; fi
done
free -m
df -h .
