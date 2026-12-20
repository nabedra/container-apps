#!/usr/bin/env bash
# PYEDGE-011. Usage: bash run.sh scripted | live | control-scripted | control-live | quick
#   scripted          the scripted-endpoint part on the SDK of this clone           (no cluster; about 5 minutes)
#   live              the live part on the SDK of this clone                        (cluster up: live prepare + enroll, image.sh; about 8 minutes)
#   control-scripted  the scripted part on the SDK copy that reads the whole body first (mutate.py)
#   control-live      the live follow and the retained read on that copy             (same cluster, app pyedge011-c)
#   quick             debugging the harness only (small counts, judges nothing)
# Environment (defaults of this record): LIVE_PREFIX=nca-bl-pyedge011 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t12
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
ASSETS="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-011/rerun"   # second attempt; the first attempt's data is one level up
# Binary of the second attempt (set it by path, never through rel/CURRENT):
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2b0f1eaa}
# Timing rule of the second attempt: before a counted part wait until the 1-minute load is below 8 (every 30 s, up to 30 minutes).
waitload() {
  local i l
  for i in $(seq 0 60); do
    l=$(cut -d' ' -f1 /proc/loadavg)
    if awk -v l="$l" 'BEGIN{exit !(l < 8)}'; then echo "load $l below 8 after $((i*30)) s"; return; fi
    sleep 30
  done
  echo "load still $(cut -d' ' -f1 /proc/loadavg) after 30 minutes: running anyway"
}
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyedge011} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
MUT=${MUT:-$HOME/nca123/rel/mut-PYEDGE-011}
cd "$REPO"
head_info() {
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "uptime $(uptime)"
  echo "/mnt/c: $(df -BG /mnt/c | tail -1)"
}
case "${1:-}" in
scripted)
  mkdir -p "$ASSETS/scripted"; waitload
  { head_info; python3 "$HERE/scripted.py" --out "$ASSETS/scripted"; echo "exit code $?"; } 2>&1 | tee "$ASSETS/scripted/run.log" ;;
live)
  mkdir -p "$ASSETS/live"; waitload
  { head_info; python3 "$HERE/live_check.py" --out "$ASSETS/live"; echo "exit code $?"; } 2>&1 | tee "$ASSETS/live/run.log" ;;
control-scripted)
  mkdir -p "$ASSETS/control-scripted"; waitload
  python3 "$HERE/mutate.py" "$MUT" | tee "$ASSETS/control-scripted/run.log"
  diff -u "$REPO/sdk/python/src/nabedra_container_apps/_transport.py" "$MUT/nabedra_container_apps/_transport.py" | tee "$ASSETS/control-scripted/mutant.diff" | tee -a "$ASSETS/control-scripted/run.log"
  { head_info; NCA_SDK_SRC="$MUT" python3 "$HERE/scripted.py" --sdk "$MUT" --out "$ASSETS/control-scripted"; echo "exit code $? (must not be 0)"; } 2>&1 | tee -a "$ASSETS/control-scripted/run.log" ;;
control-live)
  mkdir -p "$ASSETS/control-live"; waitload
  test -d "$MUT" || python3 "$HERE/mutate.py" "$MUT"
  { head_info; python3 "$HERE/live_check.py" --control --sdk "$MUT" --out "$ASSETS/control-live"; echo "exit code $? (must not be 0)"; } 2>&1 | tee "$ASSETS/control-live/run.log" ;;
quick)
  mkdir -p "$REPO/.run/quick"
  python3 "$HERE/scripted.py" --quick --out "$REPO/.run/quick" 2>&1 | tail -5
  python3 "$HERE/live_check.py" --quick --out "$REPO/.run/quick" 2>&1 | tail -40 ;;
*)
  echo "usage: run.sh scripted|live|control-scripted|control-live|quick" >&2; exit 2 ;;
esac
git status --short sdk daemon
