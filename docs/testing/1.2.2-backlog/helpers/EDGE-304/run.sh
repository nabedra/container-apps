#!/usr/bin/env bash
# EDGE-304: a fresh cluster and the check. The cluster is left up (`~/nca123/bin/live clean` removes it).
# Usage: run.sh OUT_DIR [SCENARIO ...]      (no scenario: all of them; the control runs `a`)
# env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE, NCA_BIN (default the binary of ~/nca123/rel/CURRENT),
#      HOLD (seconds each scenario is held; 150)
set -uo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [SCENARIO ...]}")
shift
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
mkdir -p "$OUT"
{
    echo "commit $(git -C "$HERE" rev-parse HEAD)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1) $("$NCA_BIN" --version)"
    echo "host: kernel $(uname -r), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, docker $(docker version --format '{{.Server.Version}}')"
    echo "start $(uptime)"
} >"$OUT/run.txt"

bash "$HERE/up.sh" "$OUT"
rc=$?
echo "up exit $rc" >>"$OUT/run.txt"
[ "$rc" = 0 ] || { tail -20 "$OUT/up.log"; exit 2; }

python3 -u "$HERE/check.py" "$OUT" "$@" 2>&1 | tee "$OUT/run.log"
rc=${PIPESTATUS[0]}
docker exec "$LIVE_PREFIX-client" cat /signals/proxy.log >"$OUT/proxy.jsonl" 2>/dev/null
for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null | gzip >"$OUT/journal-$m.txt.gz"
done
echo "check exit $rc" >>"$OUT/run.txt"
echo "end $(uptime)" >>"$OUT/run.txt"
exit "$rc"
