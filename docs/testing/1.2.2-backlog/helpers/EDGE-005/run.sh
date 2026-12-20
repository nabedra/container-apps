#!/usr/bin/env bash
# EDGE-005 live run. Usage: run.sh product|control OUT_DIR
#   product: one-machine cluster (up.sh) on ~/nca123/rel/nca-2b0f1eaa (override with NCA_BIN), then run.py with seeds 0..20.
#   control: the same on ~/nca123/rel/mut-EDGE-005 (no-last-voter-check.patch, built with ~/nca123/bin/mutant on ref
#            2b0f1eaa), seed 0 only.
#   diagnose: the product binary, diagnose.py (seeds 13 and 16 once more, then 21 windows with no command).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh cluster is made for the run and removed
# afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t12}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|control OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
if [ "$MODE" = control ]; then export NCA_BIN=$HOME/nca123/rel/mut-EDGE-005; else export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2b0f1eaa}; fi
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
mkdir -p "$OUT"
cd "$SELF/../../../../.."
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
# The CLI context of the host side: the key goes from the key file to the CLI on stdin, nothing is printed.
mkdir -p -m 700 "$LIVE_WORK/home"
HOME="$LIVE_WORK/home" "$LIVE_WORK/nca" context add e5 --endpoint "https://$LIVE_SUBNET_PREFIX.11:7400" --api-key-stdin <"$LIVE_WORK/api_key" >/dev/null || exit 2
HOME="$LIVE_WORK/home" "$LIVE_WORK/nca" context use e5 >/dev/null || exit 2
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" nca --version; "$PY" --version; uname -r; } >"$OUT/env.txt" 2>&1
if [ "$MODE" = diagnose ]; then
    "$PY" "$SELF/diagnose.py" "$OUT" >"$OUT/check.log" 2>&1
else
    "$PY" "$SELF/run.py" "$OUT" "$MODE" >"$OUT/check.log" 2>&1
fi
rc=$?
echo "exit $rc" >>"$OUT/check.log"
docker exec "$LIVE_PREFIX-m1" sh -c "journalctl -u nca --no-pager | grep 'audit action=' | sed -E 's/request_id=.*//' | cut -c1-200" >"$OUT/audit-lines.txt" 2>&1
uptime >>"$OUT/env.txt"
grep -E '"ok": false|DONE|Traceback|Error|exit ' "$OUT/check.log" | cut -c1-400 | tail -40
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
