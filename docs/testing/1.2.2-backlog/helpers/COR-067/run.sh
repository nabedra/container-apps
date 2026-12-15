#!/usr/bin/env bash
# COR-067 on a fresh live cluster. Usage: run.sh product|mutant OUTDIR
#   product: the binary named in ~/nca123/rel/CURRENT.   mutant: NCA_BIN=~/nca123/rel/mut-COR-067
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE in the environment. The cluster is created and
# removed here; the check itself is check.py.
set -u
mode=${1:?product|mutant}; out=${2:?outdir}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
[ "$mode" = mutant ] && export NCA_BIN=$HOME/nca123/rel/mut-COR-067
live=$HOME/nca123/bin/live
mkdir -p "$out"
"$live" clean >/dev/null 2>&1 || true
"$live" prepare >"$out/prepare.log" 2>&1 && "$live" enroll >"$out/enroll.log" 2>&1 || { echo "cluster did not come up"; exit 2; }
sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" | tee "$out/binary.sha256"
python3 "$here/check.py" "$out" --mode "$mode"
rc=$?
echo "check exit $rc" | tee -a "$out/run.log"
exit $rc
