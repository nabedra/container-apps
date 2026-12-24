#!/usr/bin/env bash
# SEC-003 run. Usage: run.sh OUT_DIR [check.py options]
#   product:  NCA_BIN=$HOME/nca123/rel/nca-18e390aa bash run.sh OUT/product
#   control:  NCA_BIN=$HOME/nca123/rel/mut-SEC-003 bash run.sh OUT/mutant --phases main
#             (mutant of revoke-keeps-token-that-registered-a-machine.patch, built with
#              ~/nca123/bin/mutant PATCH ~/nca123/rel/mut-SEC-003 18e390aa)
# Builds the fleet (seven idle machines), enrols five as controllers, runs check.py, writes env.txt, then removes everything of the prefix.
# KEEP=1 keeps the fleet, REUSE=1 uses the fleet that is up.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-sec003} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-18e390aa} FLEET_SIZE=7 PYTHONDONTWRITEBYTECODE=1
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [options]}")
shift
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ -z "${REUSE:-}" ]; then
    bash "$SELF/up.sh" --clean >/dev/null 2>&1
    bash "$SELF/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
    python3 -B "$SELF/enroll.py" >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 2; }
fi
{ git rev-parse HEAD; sha256sum "$NCA_BIN"; uptime; python3 --version
  docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version; docker exec "$LIVE_PREFIX-m1" sha256sum /usr/local/bin/nca; uname -r; } >"$OUT/env.txt" 2>&1
python3 -B "$SELF/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/stdout.log"
grep -E "SUMMARY|FAILED|ALL EXPECTATIONS|SOME EXPECTATIONS|EXCEPTION|Traceback|exit |^  (main|control|second)" "$OUT/stdout.log" | cut -c1-300 | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" --clean >/dev/null 2>&1
fi
exit "$rc"
