#!/usr/bin/env bash
# VUPD-001: a machine container m6 with the binary given (release A) tries to join the cluster that
# moved to B. Usage: join_old.sh BINARY OUTDIR. Needs FIX_PREFIX and FIX_SUBNET. The token is never
# written. m6 stays until `cluster.sh down` removes it.
set -uo pipefail
binary=$(realpath "$1")
out=$2
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../../.." && pwd)
export LIVE_PREFIX=$FIX_PREFIX LIVE_SUBNET_PREFIX=$FIX_SUBNET LIVE_WORK=$HOME/nca127/live-$FIX_PREFIX
export CLIENT_IMAGE=python:3.11-slim-bookworm
# shellcheck disable=SC1091
source "$ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +e
MACHINES=(m6)
ip_of() { echo "$LIVE_SUBNET_PREFIX.$((10 + ${1#m}))"; }

start_machines || { echo "m6 did not start"; exit 1; }
wait_until 90 "inner docker on m6" inner_docker_up m6 || echo "no inner docker on m6"
docker cp "$binary" "$(ctr m6):/usr/local/bin/nca"
mx m6 nca install </dev/null >>"$LOG" 2>&1
wait_until 60 "NCA socket on m6" mx m6 test -S /run/nca/nca.sock || echo "no socket on m6"
mx m6 nca version </dev/null | tee "$out/join-old-version.txt"
token=$(nca_on m1 machine invite --role worker </dev/null | python3 -I "$HERE/lj.py" get value)
[ -n "$token" ] || { echo "no token"; exit 1; }
printf '%s\n' "$token" |
    mx m6 nca join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of m6):7400" >"$out/join-old.txt" 2>&1
rc=$?
unset token
echo "$rc" >"$out/join-old.rc"
echo "join exit status $rc"
cat "$out/join-old.txt"
sleep 5
nca_on m1 machines </dev/null >"$out/machines-after-join.json"
python3 -I -c 'import json,sys; print("machines listed:", len(json.load(open(sys.argv[1]))["items"]))' "$out/machines-after-join.json"
mx m6 journalctl -u nca --no-pager -o short-iso-precise </dev/null >"$out/m6.nca.log" 2>&1
grep -c . "$out/m6.nca.log"
