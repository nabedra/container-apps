#!/usr/bin/env bash
# SEC-046 live run. Usage: run.sh OUT
#   export LIVE_PREFIX=nca-bl-sec046 LIVE_SUBNET_PREFIX=172.31.244 LIVE_CLONE=t3 NCA_BIN=/home/dev/nca123/rel/nca-62699a1a
#   bash run.sh OUT       (up.sh: five machines, two registries, four images; check.py all; check.py scrub; the cluster, the registries and
#                          the private store are removed at the end)
# For the negative control: the same command on the same prefix with NCA_BIN set to a build of no-assignment-check.patch and another OUT.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec046} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.244} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export SEC046_OUT=$(realpath -m "${1:?usage: run.sh OUT}")
mkdir -p "$SEC046_OUT"
bash "$HERE/up.sh" --clean >/dev/null 2>&1
{
    echo "# binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "# load average at the start $(cut -d' ' -f1-3 /proc/loadavg)"
} >"$SEC046_OUT/run.log"
bash "$HERE/up.sh" "$SEC046_OUT/up.log" >>"$SEC046_OUT/run.log" 2>&1 || { echo "up failed"; tail -5 "$SEC046_OUT/up.log"; exit 2; }
python3 "$HERE/check.py" all >>"$SEC046_OUT/run.log" 2>&1
echo "# check.py exit $?; load average at the end $(cut -d' ' -f1-3 /proc/loadavg)" >>"$SEC046_OUT/run.log"
python3 "$HERE/check.py" scrub >>"$SEC046_OUT/run.log" 2>&1
gzip -f "$SEC046_OUT/decisions.jsonl"
bash "$HERE/up.sh" --clean >/dev/null 2>&1
grep -c '^HOLDS' "$SEC046_OUT/run.log" | sed 's/^/HOLDS lines: /'
grep -c '^FAILS' "$SEC046_OUT/run.log" | sed 's/^/FAILS lines: /'
grep '^FAILS' "$SEC046_OUT/run.log" | cut -c1-260
