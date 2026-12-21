#!/usr/bin/env bash
# COR-317 on a live cluster that `live prepare && live enroll` made (4 machines: controllers m1 m2 m4, worker m3).
# Usage: bash run.sh OUT_DIR          N = 2 events of each type unless NCA_FULL=1 (the record's 20) or C317_N is set
# Writes only below OUT_DIR. Exit 0 when every required expectation holds; the sentences of the record that 1.2 changed are reported
# (LITERAL-TRUE / LITERAL-FALSE) and do not set the exit code. Exit 97 with "runner without WireGuard" in OUT_DIR/runner.txt when the
# daemon could not set up the WireGuard overlay (not used by this check; looked at as RUNNER.md asks).
# Defaults of the record: LIVE_PREFIX=nca-bl-cor317 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t11
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor317} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t11}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR}")
mkdir -p "$OUT"
if [ "${NCA_FULL:-0}" = 1 ]; then N=20; else N=${C317_N:-2}; fi
{
    date -u
    uptime
    echo "N $N label ${C317_LABEL:-product} kernel $(uname -r) cpus $(nproc) mem_mib $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)"
    echo "docker $(docker version --format '{{.Server.Version}}') python $(python3 --version 2>&1)"
    echo "binary sha256 $(sha256sum "$(cat "$HOME/nca123/rel/CURRENT")" | cut -c1-64) $(cat "$HOME/nca123/rel/CURRENT" | sed 's#.*/##')"
    echo "commit $(git -C "$HERE" rev-parse HEAD 2>/dev/null)"
} >"$OUT/uptime.txt" 2>&1
if docker exec "$LIVE_PREFIX-m1" sh -c 'journalctl -u nca --no-pager 2>/dev/null | grep -q "wg could not configure the local WireGuard identity"'; then
    echo "runner without WireGuard" >"$OUT/runner.txt"
    exit 97
fi
bash "$HERE/image.sh" >"$OUT/image.txt" 2>&1 || { tail -5 "$OUT/image.txt"; echo "image exit 1" >>"$OUT/uptime.txt"; exit 2; }
python3 -B "$HERE/check.py" --n "$N" --out "$OUT" --label "${C317_LABEL:-product}" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
echo "check exit $rc" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
exit "$rc"
