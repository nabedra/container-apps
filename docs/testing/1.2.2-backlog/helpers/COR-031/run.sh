#!/usr/bin/env bash
# COR-031 live run. Usage: run.sh OUT_DIR   (the cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); SEEDS, OPS and CAP are passed to check.py.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor031} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.233} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export PYTHONPATH=$ROOT/sdk/python/src PYTHONDONTWRITEBYTECODE=1
{
    echo "commit $(git -C "$ROOT" rev-parse HEAD)"
    echo "binary $(cut -d' ' -f1 "$HOME/nca123/live-$LIVE_PREFIX/candidate.sha256")"
    docker exec "$LIVE_PREFIX-m1" nca --version
    echo "python $(python3 -c 'import platform; print(platform.python_version())'), cpus $(nproc)"
    echo "start $(uptime)"
} >"$OUT/run.txt" 2>&1
cat "$OUT/run.txt"
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
status=${PIPESTATUS[0]}
{
    echo "git status of sdk daemon aws-handler: [$(git -C "$ROOT" status --porcelain -- sdk daemon aws-handler)]"
    echo "end $(uptime)"
    echo "check exit $status"
} >>"$OUT/run.txt"
tail -3 "$OUT/run.txt"
exit "$status"
