#!/usr/bin/env bash
# COR-318 on a live cluster that `live prepare && live enroll` made (controllers m1 m2 m4, worker m3).
# Usage: bash run.sh OUT_DIR           5 event runs (the record); C318_RUNS=1 for the shake-out; C318_LABEL=control for the mutant
# Writes only below OUT_DIR. Exit 0 when every required (1.2 reading) expectation holds; the record's sentences that 1.2 changed are
# printed as LITERAL-TRUE / LITERAL-FALSE. The check sends requests through a route and resolves names in pods, so it needs the overlay:
# exit 97 with "runner without WireGuard" in OUT_DIR/runner.txt when the daemon could not set it up.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor318} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
RUNS=${C318_RUNS:-5}
{
    date -u
    uptime
    echo "runs $RUNS label ${C318_LABEL:-product} kernel $(uname -r) cpus $(nproc) mem_mib $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)"
    echo "docker $(docker version --format '{{.Server.Version}}') python $(python3 --version 2>&1)"
    echo "binary sha256 (the copy the machines run) $(cut -c1-64 "$HOME/nca123/live-$LIVE_PREFIX/candidate.sha256")"
    echo "commit $(git -C "$HERE" rev-parse HEAD 2>/dev/null)"
} >"$OUT/uptime.txt" 2>&1
if docker exec "$LIVE_PREFIX-m1" sh -c 'journalctl -u nca --no-pager 2>/dev/null | grep -q "wg could not configure the local WireGuard identity"'; then
    echo "runner without WireGuard" >"$OUT/runner.txt"
    exit 97
fi
bash "$HERE/image.sh" >"$OUT/image.txt" 2>&1 || { tail -5 "$OUT/image.txt"; echo "image exit 1" >>"$OUT/uptime.txt"; exit 2; }
python3 -B "$HERE/check.py" --runs "$RUNS" --out "$OUT" --label "${C318_LABEL:-product}" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
echo "check exit $rc" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
exit "$rc"
