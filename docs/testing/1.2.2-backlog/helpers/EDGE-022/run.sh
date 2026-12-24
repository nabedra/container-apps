#!/usr/bin/env bash
# EDGE-022 run. Usage: run.sh OUT_DIR
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN (defaults below). CHECK_ARGS is passed to check.py
# (`--seeds 1-25`, `--no-live`). KEEP=1 leaves the fleet up, REUSE=1 continues on the fleet that is up.
# A fleet of three idle machines; the check initialises it with `--machine-prefix 29`. Exit 0 when every check holds.
#   product:  NCA_BIN=~/nca123/rel/nca-be1fcf99 bash run.sh OUT/product
#   control:  NCA_BIN=~/nca123/rel/mut-EDGE-022 bash run.sh OUT/control
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge022} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CLONE=${LIVE_CLONE:-t9}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99} FLEET_SIZE=3
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$SELF/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
cd "$SELF/../../../../.."
extra=()
if [ -z "${REUSE:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
    nice -n 10 bash "$FLEET" up "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
    { git rev-parse HEAD; sha256sum "$NCA_BIN"; uptime; python3 --version; uname -r
      docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
      docker exec "$LIVE_PREFIX-m1" nca --version; docker exec "$LIVE_PREFIX-m1" sha256sum /usr/local/bin/nca; nproc; free -h | head -2; } >"$OUT/env.txt" 2>&1
else
    extra=(--reuse)
fi
# shellcheck disable=SC2086
nice -n 10 python3 "$SELF/check.py" "$OUT" "${extra[@]}" ${CHECK_ARGS:-} >>"$OUT/stdout.log" 2>&1
rc=$?
echo "exit $rc" | tee -a "$OUT/stdout.log"
tail -3 "$OUT/stdout.log"
if [ -z "${KEEP:-}" ]; then
    bash "$FLEET" clean >/dev/null 2>&1
fi
exit "$rc"
