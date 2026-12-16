#!/usr/bin/env bash
# assert-nopy.sh CONTAINER: the machine holds no python3 binary, no libpython and no *.py file.
# Prints one `key=value` line per fact and exits 1 if the machine fails the assertion. Run from the WSL host.
#   command_v    what `command -v python3 python python3.11 python3.12 python3.13` print inside the machine (must be empty)
#   rootfs       files of the machine's own file system (everything but /proc /sys /dev and the inner Docker's
#                /var/lib/docker): names *.py, *.pyc, python*, libpython*  (must be 0)
#   dockerdata   the same names inside /var/lib/docker, which holds the image layers of the inner Docker (workload
#                images, outside the record; reported, not asserted)
#   libpython    shared libraries named libpython* in the loader's cache (ldconfig -p; must be 0)
set -u
c=${1:?container}
out=$(docker exec -i "$c" sh -c '
cv=$(command -v python3 python python3.11 python3.12 python3.13 2>/dev/null | tr "\n" " ")
echo "command_v=[$cv]"
r=$(find / \( -path /proc -o -path /sys -o -path /dev -o -path /var/lib/docker \) -prune -o \( -name "*.py" -o -name "*.pyc" -o -name "python*" -o -name "libpython*" \) -print 2>/dev/null)
echo "rootfs=$(printf "%s" "$r" | grep -c .)"
printf "%s\n" "$r" | head -5 | sed "s/^/rootfs_hit=/"
d=$(find /var/lib/docker \( -name "*.py" -o -name "*.pyc" -o -name "python*" -o -name "libpython*" \) -print 2>/dev/null)
echo "dockerdata=$(printf "%s" "$d" | grep -c .)"
printf "%s\n" "$d" | head -5 | sed "s/^/dockerdata_hit=/"
echo "libpython=$(ldconfig -p 2>/dev/null | grep -ci libpython)"
' 2>&1)
printf '%s\n' "$out" | sed "s/^/$c /"
printf '%s\n' "$out" | grep -qx 'command_v=\[\]' || exit 1
printf '%s\n' "$out" | grep -qx 'rootfs=0' || exit 1
printf '%s\n' "$out" | grep -qx 'libpython=0' || exit 1
exit 0
