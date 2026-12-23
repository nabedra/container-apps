#!/usr/bin/env bash
# COR-203 runner. Usage: run.sh OUT_DIR [check.py arguments]
# Before: export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE (NCA_BIN for a control); ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
# Runs check.py on the cluster that is up and writes only below OUT_DIR; exit 1 when a judged line fails.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor203} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [check.py arguments]}")
shift
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
mkdir -p "$OUT"
cd "$SELF/../../../../.."
{
    git rev-parse HEAD
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" nca --version
    sha256sum "$LIVE_WORK/nca" | cut -d' ' -f1
    python3 --version
    uname -r
    echo "cpus $(nproc) memory_mib $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)"
} >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
rc=$?
echo "check exit $rc" >"$OUT/run.txt"
uptime >>"$OUT/env.txt"
docker logs "$LIVE_PREFIX-registry" 2>&1 | grep -E '/manifests/' | gzip >"$OUT/registry-manifests.log.gz"
grep -E '^\[.*\] (FAIL|FAILED|SUMMARY)|Traceback' "$OUT/stdout.log" | cut -c1-400 | tail -60
exit "$rc"
