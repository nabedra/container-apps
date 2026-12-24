#!/usr/bin/env bash
# COR-066 on a fresh `live prepare && live enroll` cluster (LIVE_PREFIX, LIVE_SUBNET_PREFIX,
# LIVE_CLONE): leaves three machines, all controllers, runs check.py and judges it with analyze.py.
#   bash run.sh OUT_DIR
# COR066_SEEDS, COR066_PARALLEL, COR066_STARTS, COR066_IDLE and COR066_ADOPT: see check.py.
set -uo pipefail
export PYTHONDONTWRITEBYTECODE=1
here=$(cd "$(dirname "$0")" && pwd)
out=$1
mkdir -p "$out"
m1=$LIVE_PREFIX-m1

{
    echo "commit $(git -C "$here" rev-parse HEAD)"
    echo "binary $(docker exec "$m1" sha256sum /usr/local/bin/nca | cut -d' ' -f1) $(docker exec "$m1" nca --version)"
    echo "kernel $(uname -r), $(nproc) CPUs, $(awk '/MemTotal/ {printf "%.1f", $2/1048576}' /proc/meminfo) GiB"
    echo "docker host $(docker version --format '{{.Server.Version}}'), machine $(docker exec "$m1" docker version --format '{{.Server.Version}}')"
    echo "python $(python3 --version)"
    echo "start $(date -u +%FT%TZ) $(uptime)"
} | tee "$out/env.txt"

# The record names 3 nodes: the worker leaves, m1, m2 and m4 (the three controllers) stay.
bash "$HOME/nca123/bin/live" cli m1 machine remove 0000000000000003 </dev/null || exit 2
bash "$HOME/nca123/bin/live" cli m1 machines </dev/null |
    python3 -c 'import json,sys; m=json.load(sys.stdin)["items"]; print("machines", [(x["id"][-1], x["role"], x["state"]) for x in m]); sys.exit(len(m) != 3)' |
    tee -a "$out/env.txt" || exit 2

python3 -u "$here/check.py" "$out" 2>&1 | tee "$out/check.log"
check=${PIPESTATUS[0]}
echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$out/env.txt"
python3 "$here/analyze.py" "$out"
judge=$?
gzip -9 -f "$out"/events-*.jsonl "$out"/views-*.jsonl "$out"/requests-*.jsonl "$out"/listings.jsonl \
    "$out"/api.jsonl "$out"/ops.jsonl 2>/dev/null
echo "check exit $check, analyze exit $judge"
[ "$check" = 0 ] && [ "$judge" = 0 ]
