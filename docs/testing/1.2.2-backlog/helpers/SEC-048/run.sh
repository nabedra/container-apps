#!/usr/bin/env bash
# SEC-048 live run. Usage: run.sh OUT_DIR      (SKIP_UP=1: the machines of up.sh are already there)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). One full run; the machines, the
# registry, the client and $LIVE_WORK (admin key, saved identities, backups, authorities) are removed afterwards
# unless KEEP=1. Exit 0 when every statement holds.
#   product:  NCA_BIN=~/nca123/rel/nca-62699a1a bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-SEC-048  bash run.sh OUT/mutant     (build: accept-stale-trust.patch)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec048} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-62699a1a}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${SKIP_UP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/pre-clean.log" clean >/dev/null 2>&1
    bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; cut -d' ' -f1-3 /proc/loadavg; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
{ cut -d' ' -f1-3 /proc/loadavg; } >>"$OUT/env.txt"
grep -E "^(PASS|FAIL|OBSERVED)|statements hold|Traceback|Error|exit " "$OUT/stdout.log" | cut -c1-330 | tail -170
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
fi
exit "$rc"
