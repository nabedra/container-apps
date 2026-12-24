#!/usr/bin/env bash
# COR-109: one run on a live cluster, then the judgement. Usage: run.sh OUTDIR
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported and `live prepare && live enroll` done.
# C109_SEEDS and C109_LIVE choose what this cluster runs (run.py); default all 20 seeds and the live part.
# Exit status is check.py's: 0 when every required check holds, 1 otherwise.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?output directory}")"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep 'wg could not configure' >/dev/null; then
    echo 'runner without WireGuard' | tee "$OUT/wireguard.txt"
    exit 97
fi
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -d' ' -f1 | tee "$OUT/binary.sha256"
{
    printf 'kernel %s, %s CPUs, %s MiB memory\n' "$(uname -r)" "$(nproc)" "$(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)"
    printf 'host docker %s, machine docker %s\n' "$(docker version --format '{{.Server.Version}}')" \
        "$(docker exec "$LIVE_PREFIX-m1" docker version --format '{{.Server.Version}}')"
    printf 'commit %s\n' "$(git -C "$HERE" rev-parse HEAD)"
} | tee "$OUT/env.txt"
python3 "$HERE/run.py" "$OUT" 2>&1 | tee "$OUT/run.log"
rc=${PIPESTATUS[0]}
for m in m1 m2 m4; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca -o short-iso-precise --utc --no-pager | gzip -9 >"$OUT/journal-$m.txt.gz"
done
[ "$rc" = 0 ] || { echo "run.py failed rc=$rc"; exit "$rc"; }
python3 "$HERE/stall.py" "$OUT" | tee "$OUT/stall.log"
python3 "$HERE/analyze.py" "$OUT" >"$OUT/analysis.txt"
python3 "$HERE/journal.py" "$OUT"
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
gzip -9 "$OUT"/round-*.json "$OUT"/state-*.json "$OUT"/rx.jsonl "$OUT"/results.json
exit "$rc"
