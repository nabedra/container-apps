#!/usr/bin/env bash
# FT-014 live run. Usage: run.sh product|mutant OUT_DIR
#   mutant: ~/nca123/rel/mut-FT-014 is the daemon, built with
#           ~/nca123/bin/mutant helpers/FT-014/pull-in-pass-no-limit.patch ~/nca123/rel/mut-FT-014 4d75c7d5
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE (defaults below), NCA_BIN (product) and optionally PHASES (a,b,tag),
# HOLD (seconds of stall per phase, 730) and CYCLES (180,480). SKIP_CLUSTER=1 reuses the running cluster and its stub.
# A fresh four-machine cluster and stub registry are made for every run and removed afterwards unless KEEP=1.
# Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft014} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t11}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
export FT014_MODE=$MODE OUT
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-FT-014; else export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}; fi
LIVE=$HOME/nca123/bin/live
mkdir -p "$OUT"
cd "$SELF/../../../../.."
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
    docker rm -f "$LIVE_PREFIX-stub" >/dev/null 2>&1
    "$LIVE" clean >/dev/null 2>&1
    "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
    "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 2; }
    bash "$SELF/stub-up.sh" "$OUT/stub" >"$OUT/stub-up.log" 2>&1 || { tail -5 "$OUT/stub-up.log"; exit 2; }
fi
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m2" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m2" nca --version; docker exec "$LIVE_PREFIX-m2" sha256sum /usr/local/bin/nca; } >"$OUT/env.txt" 2>&1
"$PY" "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
docker logs "$LIVE_PREFIX-stub" >"$OUT/stub/container.log" 2>&1
docker stop -t 5 "$LIVE_PREFIX-stub" >/dev/null 2>&1   # SIGTERM: the stub writes the connections still open as "stub-stopped"
cut -c1-900 "$OUT/run.log" | grep -E "CHECK|ENV|TAG_PROBE|ABANDON|ATTEMPTS|END|Traceback|Error|exit" | tail -80
if [ -z "${KEEP:-}" ] && [ "${SKIP_CLUSTER:-}" != 1 ]; then
    docker rm -f "$LIVE_PREFIX-stub" >/dev/null 2>&1
    "$LIVE" clean >/dev/null 2>&1
fi
exit "$rc"
