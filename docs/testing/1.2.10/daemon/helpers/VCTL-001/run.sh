#!/usr/bin/env bash
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
HERE=$root/scripts/live
export LIVE_PREFIX=${LIVE_PREFIX:-nca-vctl001-$$} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.211}
NCA_BIN=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
MACHINES=(m1 m2 m3 m4 m5 m6)
if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then
    echo "fixture network already in use" >&2
    exit 1
fi
cleanup() {
    teardown
    rm -f "$LOG"
    rmdir "$WORK"
}
trap cleanup EXIT
git -C "$root" rev-parse HEAD >"$out/revision"
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$out/binary.sha256"
start_machines
for m in "${MACHINES[@]}"; do
    wait_until 90 "inner docker on $m" inner_docker_up "$m"
    docker cp "$NCA_BIN" "$(ctr "$m"):/usr/local/bin/nca"
done
python3 -u "$here/check.py" "$out"
