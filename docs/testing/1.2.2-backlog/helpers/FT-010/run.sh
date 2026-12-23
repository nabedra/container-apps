#!/usr/bin/env bash
# FT-010 live run. Usage: run.sh product|mutant OUT_DIR [CAUSES]
#   CAUSES: comma list of absent, error, creds, exit (default: all four, one after the other).
#   mutant: the binary of ~/nca123/rel/CURRENT (or NCA_BIN) was built with ./fixed-one-second-retry.patch.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh three-machine cluster is made for
# every run and removed afterwards unless KEEP=1. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t15} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.124} LIVE_CLONE=${LIVE_CLONE:-t15}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR [CAUSES]}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR [CAUSES]}")
export FT010_CAUSES=${3:-absent,error,creds,exit}
PY=${PY:-$(command -v python3.13 || command -v python3)}
export FT010_MODE=$MODE OUT
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export NCA_BIN_USED=$NCA_BIN
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT"
cd "$SELF/../../../../.."
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { tail -20 "$OUT/up.log"; exit 2; }
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{
    git rev-parse HEAD
    echo "daemon tree $(git rev-parse HEAD:daemon)"
    "$NCA_BIN" --version
    echo "$(uname -r), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    uptime
    docker version --format 'host docker {{.Server.Version}}'
    docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
} >"$OUT/env.txt" 2>&1
cat "$OUT/env.txt" "$OUT/binary.sha256"
"$PY" "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
cut -c1-1200 "$OUT/run.log" | grep -E "CHECK|END|Traceback|Error|raise |File " | tail -90
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
fi
exit "$rc"
