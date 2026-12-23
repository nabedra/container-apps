#!/usr/bin/env bash
# RES-301 live run.  Usage: run.sh OUT_DIR STEP...
#   up                 the cluster of up.sh (removed first)
#   fixtures           check.py fixtures
#   main:FIRST:LAST    check.py main (seeds of 30 operations)
#   shrink             check.py shrink (changes m3: run it after main, or on a fresh cluster)
#   release:FIRST:LAST check.py release (seeds of 30 steps, container removal delayed 2 s)
#   clean              remove the cluster
# NCA_BIN picks the daemon (default: the product build of dffcb3e0); a control names a mutant here. LIVE_PREFIX,
# LIVE_SUBNET_PREFIX default to this record's. Before each check the run waits up to 30 minutes for a 1-minute load
# below 12. Writes only below OUT_DIR; exit status 0 when every step held.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-res301} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-dffcb3e0} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR STEP...}")
shift
mkdir -p "$OUT"
export PYTHONPATH=$REPO/sdk/python/src:$HERE/../shared PYTHONDONTWRITEBYTECODE=1
status=0

quiet() {
    local i
    for i in $(seq 60); do
        awk '{exit !($1 < 12)}' /proc/loadavg && return 0
        sleep 30
    done
    echo "load still not below 12 after 30 minutes; running anyway"
}

note() { echo "$(date -u +%H:%M:%S) $*; load $(cut -d' ' -f1-3 /proc/loadavg); C: free $(df -BG --output=avail /mnt/c | tail -1 | tr -d ' ')" | tee -a "$OUT/run.txt"; }

for step in "$@"; do
    IFS=: read -r part first last <<<"$step"
    log="$OUT/$part${first:+-$first}.log"
    note "start $step, binary $(basename "$NCA_BIN") $(sha256sum "$NCA_BIN" | cut -c1-16)"
    case $part in
    up)
        bash "$HERE/up.sh" clean >/dev/null 2>&1
        bash "$HERE/up.sh" up "$OUT/up.log"
        rc=$?
        ;;
    clean)
        bash "$HERE/up.sh" clean >/dev/null 2>&1
        rc=0
        ;;
    fixtures | main | shrink | release)
        quiet
        python3 -B "$HERE/check.py" "$part" "$OUT" ${first:+"$first" "$last"} >"$log" 2>&1
        rc=$?
        tail -3 "$log"
        ;;
    *)
        echo "unknown step $step" >&2
        rc=2
        ;;
    esac
    note "$step exit $rc"
    [ "$rc" = 0 ] || status=1
    if [ "$part" = up ] && [ "$rc" != 0 ]; then exit 2; fi
done
exit $status
