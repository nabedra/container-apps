#!/usr/bin/env bash
# The second check of VUPD-005: the six scenarios and the control, once each, with what the brief
# asks to have recorded before each. Not part of the check: it only calls run.sh and analyze.py.
#
#   drive.sh [SCENARIO...]
set -uo pipefail
cd /home/dev/nca127/t-u5b
H=docs/testing/1.2.4/daemon/helpers/VUPD-005
Q=$HOME/nca127/bin/quiet
P=nca-v5
list=("$@")
[ ${#list[@]} -gt 0 ] || list=(a b c d e f control)
mkdir -p .run/results .run/pre
log() { printf '%s %s\n' "$(date +%T)" "$*" | tee -a .run/chain.log; }
compile_jobs() { pgrep -af 'cargo|rustc' | grep -vE '^[0-9]+ [^ ]*/sccache *$'; }

caddy_watch() {
    local sc=$1 out=.run/pre/caddy-$1.txt i m
    : >"$out"
    for i in $(seq 600); do
        grep -q ' leader .*first to move' ".run/results/$sc/run.log" 2>/dev/null && break
        sleep 1
    done
    for m in m1 m2 m3 m4; do
        printf '== %s\n' "$m" >>"$out"
        timeout 30 docker exec "$P-$m" docker ps --format '{{.Names}} {{.Image}}' </dev/null >>"$out" 2>&1
    done
}

bad=0
for sc in "${list[@]}"; do
    "$Q" on >/dev/null
    waited=0
    while [ $waited -lt 600 ]; do
        if awk '{exit !($1 < 8)}' /proc/loadavg && [ -z "$(compile_jobs)" ]; then break; fi
        sleep 15
        waited=$((waited + 15))
    done
    {
        echo "scenario=$sc"
        echo "waited_s=$waited"
        echo "date=$(date '+%F %T %Z')"
        echo "uptime=$(uptime)"
        echo "compile_jobs=$(compile_jobs | cut -c1-200 | head -5 | tr '\n' ';')"
        echo "docker_ps=$(docker ps --format '{{.Names}}' | sort | tr '\n' ' ')"
    } >.run/pre/$sc.txt
    log "begin $sc; waited ${waited}s; $(uptime); compile jobs: $(compile_jobs | wc -l)"
    rm -f ".run/results/$sc/run.log"
    "$Q" on >/dev/null
    caddy_watch "$sc" &
    watch=$!
    FIX_PREFIX=$P FIX_SUBNET=172.31.206 BASH_ENV=$PWD/.run/noquiet.env bash $H/run.sh "$sc" >.run/pre/$sc.stdout 2>&1
    rc=$?
    log "run.sh $sc exit $rc"
    wait $watch
    cp .run/pre/$sc.txt ".run/results/$sc/before.txt"
    cp .run/pre/caddy-$sc.txt ".run/results/$sc/ingress-containers.txt"
    python3 -I $H/analyze.py ".run/results/$sc" >.run/pre/$sc.analyze 2>&1
    arc=$?
    log "analyze $sc exit $arc"
    python3 -I -c '
import json,sys
r=json.load(open(sys.argv[1]))
print("on_point", r["kill_on_its_point"], "missing", r["missing_records"], r["sentences"])
print("requests", r["requests"]["sent"], "failed", r["requests"]["failed"], "max_ms", r["requests"]["max_ms"], "back", r["back"]["active_again_s"], "all_B", r["all_4_on_B_after_start_s"])
' ".run/results/$sc/result.json" 2>&1 | tee -a .run/chain.log
    on=$(python3 -I -c 'import json,sys; r=json.load(open(sys.argv[1])); print(r["kill_on_its_point"], not r["missing_records"])' ".run/results/$sc/result.json" 2>/dev/null)
    [ "$rc" = 0 ] && [ "$arc" = 0 ] && [ "$on" = "True True" ] || { bad=1; log "harness to be looked at: $sc"; }
    log "caddy: $(grep -i caddy .run/pre/caddy-$sc.txt | tr '\n' ';')"
    left=$(docker ps -a --format '{{.Names}}' | grep "^$P-" | tr '\n' ' ')
    [ -z "$left" ] || { log "left behind after $sc: $left"; bad=1; break; }
    if grep -q 'caddy:2\.10' .run/pre/caddy-$sc.txt || ! grep -q 'caddy:2\.11\.3' .run/pre/caddy-$sc.txt; then
        log "the machines do not show caddy:2.11.3; stopping"
        bad=1
        break
    fi
done
if [ $bad = 0 ]; then
    "$Q" off
    touch "$HOME/nca127/reports/t-u5b.done"
    log "released: quiet off, t-u5b.done"
else
    log "not released yet: a run needs a look"
fi
echo "end bad=$bad" >.run/drive.end
