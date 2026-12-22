#!/usr/bin/env bash
# RES-303 on a live cluster of five machines that this script makes and leaves up (remove it with `fleet.sh clean`).
# Usage: bash run.sh OUT_DIR
# NCA_BIN chooses the binary (the control passes the mutant), RES303_ARGS extra arguments of check.py
# (`--through fire1` for the control). Writes only below OUT_DIR and the fixture's work folder. Exit 0 when every required
# expectation holds. Needs m1..m4 and a fifth machine that joins later, and has time bounds: not for a GitHub runner.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res303} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-be1fcf99}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX} FLEET_SIZE=5
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT" "$LIVE_WORK"
{
    date -u
    uptime
    echo "kernel $(uname -r) cpus $(nproc) mem_mib $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)"
    echo "docker $(docker version --format '{{.Server.Version}}') python $(python3 --version 2>&1)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "tree $(git -C "$HERE" rev-parse HEAD)"
} >"$OUT/run.txt" 2>&1
bash "$HERE/../shared/fleet.sh" up "$OUT/fleet.log" || { echo "fleet exit 1" >>"$OUT/run.txt"; exit 2; }
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$LIVE_WORK/nca.sha256"
# shellcheck disable=SC2086
python3 -B "$HERE/check.py" --out "$OUT" ${RES303_ARGS:-} 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
{ echo "check exit $rc"; uptime; } >>"$OUT/run.txt"
exit "$rc"
