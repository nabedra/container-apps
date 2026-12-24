#!/usr/bin/env bash
# RES-202. Usage: run.sh OUT_DIR [product|shake|control|rerun]   and   run.sh OUT_DIR clean
# `rerun` is the join of the 3-pod case alone, after a hold of 60 s: its check S2 (720 s) fails by construction.
# Makes a fleet of six Docker machines (helpers/shared/fleet.sh), two clusters on it, runs check.py and analyze.py,
# and leaves the fleet up (remove it with `run.sh OUT_DIR clean`). NCA_BIN chooses the daemon (the control passes
# the mutant). Needs sudo without password (the container sampler reads each machine's Docker socket) and has a
# bound of 60 s: not for a GitHub runner. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res202} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t4}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} FLEET_SIZE=6
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|shake|control|clean]}")
MODE=${2:-product}
mkdir -p "$OUT"
case $MODE in
clean) bash "$FLEET" clean; exit ;;
product) ARGS=(--period 720 --quiet) ;;
shake) ARGS=(--period 30) ;;
control) ARGS=(--period 90 --no-join) ;;
rerun) ARGS=(--only a --period 60 --quiet --quiet-deploy --quiet-cap 3600) ;;
*) exit 2 ;;
esac
{
    echo "mode $MODE; $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "check commit $(git -C "$HERE" rev-parse HEAD); uncommitted files under helpers/RES-202: $(git -C "$HERE" status --porcelain -- "$HERE" | wc -l)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    echo "host $(nproc) cpus, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, kernel $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "start $(uptime)"
} >"$OUT/env.txt"
bash "$FLEET" up "$OUT/fleet.log" || { echo "fleet exit 1" >>"$OUT/env.txt"; exit 3; }
python3 -B "$HERE/check.py" --out "$OUT" "${ARGS[@]}" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
echo "check exit $rc" >>"$OUT/env.txt"
[ "$rc" = 0 ] || exit 3
python3 -B "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/checks.txt"
rc=${PIPESTATUS[0]}
{ echo "analyze exit $rc"; echo "end $(uptime)"; } >>"$OUT/env.txt"
exit "$rc"
