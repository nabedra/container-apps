#!/usr/bin/env bash
# FT-028. Usage: run.sh OUTDIR product|control [PART ...]   (the cluster must be up: ./up.sh)
#   product: setup, a quiet part (no fault, 360 s, the false-alarm count), five crash repetitions (each followed by a
#            reset), the cut repetition (cut-6, reported apart; healed at 150 s, load 30 s more), and a short crash with
#            the machine back after 20 s (return-7, record only)
#   control: setup, one crash repetition (run it on a cluster whose daemons are the mutant binary)
#   PART: quiet crash-1 .. crash-5 cut-6 return-7 (product), default all. setup is always run first unless NOSETUP=1.
# Before each timed part: uptime; if the one-minute load is above 14, wait up to 20 minutes for it to fall (gate.log).
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft028} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
OUT=$(realpath -m "${1:?out dir}"); MODE=${2:?product|control}; shift 2
PARTS=${*:-quiet crash-1 crash-2 crash-3 crash-4 crash-5 cut-6 return-7}
mkdir -p "$OUT"
gate() {  # gate NAME: log the load, wait up to 20 min for it to be at most 14
  local waited=0 l
  while :; do
    l=$(cut -d' ' -f1 /proc/loadavg)
    if awk -v l="$l" 'BEGIN{exit !(l<=14)}' || [ "$waited" -ge 1200 ]; then break; fi
    sleep 20; waited=$((waited+20))
  done
  echo "GATE $1 $(date -u +%H:%M:%S) load1=$l waited=${waited}s $(uptime | sed 's/.*load average/load average/')" | tee -a "$OUT/gate.log"
}
{ date -u; uptime; } >"$OUT/uptime-start.txt"
if [ "${NOSETUP:-0}" != 1 ]; then python3 "$HERE/run.py" setup 2>&1 | tee "$OUT/setup.log" || exit 2; fi
if [ "$MODE" = product ]; then
  for p in $PARTS; do
    gate "$p"
    case $p in
      quiet)    python3 "$HERE/run.py" quiet "$OUT" quiet-1 360 2>&1 | tee -a "$OUT/run.log" ;;
      crash-*)  python3 "$HERE/run.py" rep "$OUT" "$p" crash 2>&1 | tee -a "$OUT/run.log"
                python3 "$HERE/run.py" reset crash 2>&1 | tee -a "$OUT/run.log" ;;
      cut-*)    python3 "$HERE/run.py" rep "$OUT" "$p" cut 2>&1 | tee -a "$OUT/run.log"
                python3 "$HERE/run.py" reset cut 2>&1 | tee -a "$OUT/run.log" ;;
      return-*) python3 "$HERE/run.py" rep "$OUT" "$p" crashreturn 2>&1 | tee -a "$OUT/run.log"
                python3 "$HERE/run.py" reset crashreturn 2>&1 | tee -a "$OUT/run.log" ;;
    esac
  done
else
  gate control-1
  python3 "$HERE/run.py" rep "$OUT" control-1 crash 2>&1 | tee -a "$OUT/run.log"
fi
{ date -u; uptime; } >"$OUT/uptime-end.txt"
JUDGED=$(cd "$OUT" && ls -d crash-* cut-* control-* 2>/dev/null | while read n; do [ -f "$n/rep.json" ] && echo "$n"; done | tr '\n' ' ')
# shellcheck disable=SC2086
[ -n "$JUDGED" ] && python3 "$HERE/analyse.py" "$OUT" $JUDGED 2>&1 | tee "$OUT/analyse.log"
python3 "$HERE/extra.py" "$OUT" 2>&1 | tee "$OUT/extra.log"
