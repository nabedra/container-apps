#!/usr/bin/env bash
# VROLL-004 on Docker machines of this computer: the seven sentences on NCA and, with CONTROL, the negative control.
#
#   run.sh NCA OUT [CONTROL]     OUT: a new directory. CONTROL: a build of the same version with control.patch
#
# Exit 0 only when NCA passes all seven and, with CONTROL, that build fails (1) and (6) through its wait of 10 s.
# It needs Docker, sudo, Python 3.11, 16 CPUs and about 5 minutes for each build. EXPECTED.md says what counts.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "${1:?the nca binary}") out=${2:?a new directory} control=${3:+$(realpath "$3")}
mkdir "$out"
out=$(realpath "$out")
if [ -n "$control" ] && [ "$("$control" --version)" != "$("$binary" --version)" ]; then
    echo "The control has to be a build of the same version"
    exit 2
fi

docker image inspect nca-live-machine:1 >/dev/null 2>&1 ||
    docker build -q -t nca-live-machine:1 -f "$root/scripts/live/Dockerfile.machine" "$root/scripts/live"
for image in busybox:stable registry:2.8.3 python:3.11-slim-bookworm; do
    docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image"
done

# One timed check at a time on this computer, and none while it is busy.
exec 8>"${TMPDIR:-/tmp}/nca-timed.lock"
flock 8

# side NAME BINARY: one build on a new cluster, with the load of the computer around it.
side() {
    until awk '$1 < 8 { ok = 1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
    {
        echo "$1 $("$2" --version) $(sha256sum "$2" | cut -d' ' -f1)"
        echo "check $(git -C "$root" rev-parse HEAD), kernel $(uname -r), $(nproc) CPUs"
        echo "start $(date -u +%FT%TZ) load $(cat /proc/loadavg)"
    } >>"$out/environment.txt"
    bash "$here/cluster.sh" "$2" "$out/$1" || true
    echo "end $(date -u +%FT%TZ) load $(cat /proc/loadavg)" >>"$out/environment.txt"
}

status=0
side product "$binary"
[ -z "$control" ] || side control "$control"
echo "---- the product"
python3 -I "$here/judge.py" "$out/product" | grep -E '^(PASS|FAIL|NOT OBSERVED) ' || true
python3 -I "$here/verdict.py" product "$out/product" || status=1
if [ -n "$control" ]; then
    echo "---- the control. Only (1) and (6) are asked of it"
    python3 -I "$here/judge.py" "$out/control" | grep -E '^(PASS|FAIL|NOT OBSERVED) ' || true
    python3 -I "$here/verdict.py" control "$out/control" || status=1
fi
exit "$status"
