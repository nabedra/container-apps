#!/usr/bin/env bash
# RES-302. Usage:
#   run.sh OUT_DIR up                 a fresh cluster and the setup of the check
#   run.sh OUT_DIR zones              simultaneous shortages with no zone, zone a and zone b
#   run.sh OUT_DIR seeds FIRST-LAST   the script of the record, one seed after the other (20 seeds: 0-9 and 10-19)
#   run.sh OUT_DIR journals           the daemons' journals into OUT_DIR
#   run.sh OUT_DIR clean              remove the cluster
# A counted part is run under the shared lock, waiting inside it for a 1-minute load below 8:
#   flock ~/nca123/locks/timed.lock bash run.sh OUT_DIR timed seeds 0-9
# env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE, NCA_BIN (default the binary of ~/nca123/rel/CURRENT)
set -uo pipefail
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR up|zones|seeds|journals|clean}")
shift
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$OUT"

if [ "${1:-}" = timed ]; then
    shift
    echo "lock held $(date -u +%T) $(uptime)" >>"$OUT/run.txt"
    for _ in $(seq 60); do
        [ "$(cut -d' ' -f1 /proc/loadavg | cut -d. -f1)" -lt 8 ] && break
        sleep 30
    done
    echo "load wait over $(date -u +%T) $(uptime)" >>"$OUT/run.txt"
fi

case ${1:-} in
up)
    {
        echo "commit $(git -C "$HERE" rev-parse HEAD)"
        echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1) $("$NCA_BIN" --version)"
        echo "host: kernel $(uname -r), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, docker $(docker version --format '{{.Server.Version}}')"
    } >>"$OUT/run.txt"
    echo "up starts $(date -u +%T) $(uptime)" >>"$OUT/run.txt"
    bash "$HERE/up.sh" up "$OUT/up.log" || { echo "up exit 2" >>"$OUT/run.txt"; tail -20 "$OUT/up.log"; exit 2; }
    python3 -u "$HERE/check.py" setup "$OUT"
    rc=$?
    echo "setup exit $rc $(date -u +%T) $(uptime)" >>"$OUT/run.txt"
    exit $rc
    ;;
zones | seeds)
    part="$*"
    echo "$part starts $(date -u +%T) $(uptime)" >>"$OUT/run.txt"
    python3 -u "$HERE/check.py" "$1" "$OUT" ${2:-}
    rc=$?
    echo "$part exit $rc $(date -u +%T) $(uptime)" >>"$OUT/run.txt"
    exit $rc
    ;;
journals)
    for m in m1 m2 m3 m4 m5 m6; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso-precise 2>/dev/null |
            grep -E ' (WARN|ERROR) |leader|election|Started|Stopped' | gzip >"$OUT/journal-$m.txt.gz"
    done
    ;;
clean)
    bash "$HERE/up.sh" clean
    ;;
*)
    echo "usage: run.sh OUT_DIR up|zones|seeds FIRST-LAST|journals|clean" >&2
    exit 2
    ;;
esac
