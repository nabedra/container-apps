#!/usr/bin/env bash
# REC-026 live run. Usage: run.sh OUT_DIR      (SKIP_UP=1: the machines of up.sh are already there)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). One full run; the machines, the
# registry, the client and $LIVE_WORK (backup, restore authority, keys, secret values) are removed afterwards
# unless KEEP=1. Exit 0 when every assertion holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec026} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-4d75c7d5}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${SKIP_UP:-}" ]; then
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "^(PASS|FAIL)|assertions hold|Traceback|Error|exit " "$OUT/stdout.log" | cut -c1-300 | tail -150
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
fi
exit "$rc"
