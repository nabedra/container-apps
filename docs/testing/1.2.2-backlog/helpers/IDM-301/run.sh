#!/usr/bin/env bash
# IDM-301 on the cluster that `live prepare && live enroll` made.
# Usage: run.sh OUT_DIR [check.py arguments...]
# Without arguments: the 20 seeds and the live run with NCA_FULL=1, else seed 1 and the live run.
set -uo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [check.py arguments]}")
shift
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm301} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
mkdir -p "$OUT"
BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
if [ $# -eq 0 ]; then
    if [ "${NCA_FULL:-}" = 1 ]; then set -- --seeds 1-20; else set -- --seeds 1; fi
fi
{
    echo "commit $(git -C "$SELF" rev-parse HEAD)"
    echo "binary sha256 $(sha256sum "$BIN" | cut -d' ' -f1)"
    echo "machine version $(docker exec "$LIVE_PREFIX-m1" nca --version)"
    echo "cpus $(nproc), memory $(free -g | awk '/^Mem:/{print $2}') GiB, kernel $(uname -r)"
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
    python3 --version
    echo "arguments $*"
    echo "uptime at start $(uptime)"
} >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
rc=$?
{
    echo "uptime at end $(uptime)"
    echo "lines 'could not configure the local WireGuard' in the daemon log of m1: $(docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager 2>/dev/null | grep -c 'could not configure the local WireGuard')"
    echo "check exit $rc"
} >>"$OUT/env.txt"
for m in m1 m2 m4; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager 2>/dev/null | grep -E ' autoscale( |$)|autoscale .*from=' >"$OUT/autoscale-$m.log" || true
done
grep -E 'CHECK FAIL|Traceback|Error|done in|wave of|checks:' "$OUT/stdout.log" | cut -c1-500 | tail -80
cat "$OUT/env.txt"
exit "$rc"
