#!/usr/bin/env bash
# The final round of VUPD-005: the six scenarios and the control, once each, with what FINAL.md asks
# to have recorded before each. Not part of the check: it only calls run.sh and analyze.py.
#
#   drive.sh SCENARIO...
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
cd "$ROOT"
P=nca-u5
mkdir -p .run/results .run/pre
log() { printf '%s %s\n' "$(date +%T)" "$*" | tee -a .run/chain.log; }
compile_jobs() { pgrep -af 'cargo|rustc' | grep -vE '^[0-9]+ [^ ]*/sccache *$'; }

for sc in "$@"; do
    waited=0
    while [ "$("$HOME/nca127/bin/clusters")" -ge 8 ] && [ $waited -lt 1800 ]; do
        sleep 60
        waited=$((waited + 60))
    done
    "$HOME/nca127/bin/quiet" wait
    {
        echo "scenario=$sc"
        echo "waited_for_clusters_s=$waited"
        echo "date=$(date '+%F %T %Z')"
        echo "uptime=$(uptime)"
        echo "clusters_up=$("$HOME/nca127/bin/clusters")"
        echo "c_free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)G"
        echo "compile_jobs=$(compile_jobs | cut -c1-160 | head -5 | tr '\n' ';')"
        echo "docker_ps=$(docker ps --format '{{.Names}}' | sort | tr '\n' ' ')"
    } >.run/pre/$sc.txt
    log "begin $sc; waited ${waited}s for clusters ($(grep -o 'clusters_up=.*' .run/pre/$sc.txt)); $(uptime); compile jobs: $(compile_jobs | wc -l)"
    bash "$HERE/run.sh" "$sc" >.run/pre/$sc.stdout 2>&1
    rc=$?
    log "run.sh $sc exit $rc"
    cp .run/pre/$sc.txt ".run/results/$sc/preflight.txt"
    python3 -I "$HERE/analyze.py" ".run/results/$sc" >.run/pre/$sc.analyze 2>&1
    arc=$?
    log "analyze $sc exit $arc"
    python3 -I -c '
import json,sys
r=json.load(open(sys.argv[1]))
print("on_point", r["kill_on_its_point"], "missing", r["missing_records"], r["sentences"])
print("requests", r["requests"]["sent"], "failed", r["requests"]["failed"], "max_ms", r["requests"]["max_ms"], "back", r["back"]["active_again_s"], "all_B", r["all_4_on_B_after_start_s"])
' ".run/results/$sc/result.json" 2>&1 | tee -a .run/chain.log
    left=$(docker ps -a --format '{{.Names}}' | grep "^$P-" | tr '\n' ' ')
    [ -z "$left" ] || { log "left behind after $sc: $left"; break; }
done
log "drive end: $*"
