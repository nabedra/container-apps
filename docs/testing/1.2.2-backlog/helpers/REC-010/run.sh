#!/usr/bin/env bash
# REC-010 run. Usage: run.sh OUT_DIR [check.py options]
#   product:  NCA_BIN=$HOME/nca123/rel/nca-d5f7f1a8 bash run.sh OUT/product
#   control:  NCA_BIN=$HOME/nca123/rel/mut-REC-010 bash run.sh OUT/control     (mutant of never-joined-is-kept-and-eligible.patch
#             built with ~/nca123/bin/mutant PATCH ~/nca123/rel/mut-REC-010 d5f7f1a8)
# Builds the fleet (four idle machines), runs check.py, writes env.txt, then removes everything of the prefix.
# KEEP=1 keeps the fleet, REUSE=1 uses the fleet that is up.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec010} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t12}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-d5f7f1a8} FLEET_SIZE=4 PYTHONDONTWRITEBYTECODE=1
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [options]}")
shift
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${REUSE:-}" ]; then
    bash "$SELF/up.sh" --clean >/dev/null 2>&1
    bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; uptime; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version; docker exec "$LIVE_PREFIX-m1" sha256sum /usr/local/bin/nca; uname -r; } >"$OUT/env.txt" 2>&1
python3 "$SELF/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "SUMMARY|FAILED|ALL EXPECTATIONS|SOME EXPECTATIONS|EXCEPTION|Traceback|exit " "$OUT/stdout.log" | cut -c1-300 | tail -60
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" --clean >/dev/null 2>&1
fi
exit "$rc"
