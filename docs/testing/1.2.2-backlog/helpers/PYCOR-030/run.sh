#!/usr/bin/env bash
# PYCOR-030. Usage: bash run.sh up | scripted | control | live | clean
#   up        3 controllers + 1 worker on nca-99c364ed (prefix nca-bl-pycor030, subnet 172.31.251)
#   scripted  scripted.py on the SDK of this clone (no cluster needed)
#   control   scripted.py on a copy of the SDK that parses money through float (must fail)
#   live      live.py against the cluster (about 10 minutes: 3 minutes of measurement, then removal and settling)
#   clean     remove the cluster
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-030"
export LIVE_PREFIX=nca-bl-pycor030 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t NCA_BIN=$HOME/nca123/rel/nca-99c364ed
mkdir -p "$OUT"
cd "$REPO"
case "${1:-}" in
up)
    { echo "uptime $(uptime)"; sha256sum "$NCA_BIN" | cut -c1-8; ~/nca123/bin/live prepare && ~/nca123/bin/live enroll; } 2>&1 | tee "$OUT/up.log" ;;
scripted) python3 "$HERE/scripted.py" 2>&1 | tee "$OUT/scripted-run1.log" ;;
control) bash "$HERE/negctl.sh" ;;
live)  # the first pass: setup, 3 minutes of measurement, removal, then the comparisons (live-run1.log)
    export NCA_ENDPOINT="https://$LIVE_SUBNET_PREFIX.12:7400" NCA_API_KEY="$(cat "$HOME/nca123/live-$LIVE_PREFIX/api_key")" \
           NCA_FIXTURE_IMAGE="$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable"
    { echo "uptime $(uptime)"; echo "commit $(git rev-parse HEAD)"; python3 "$HERE/live.py" "$OUT"; echo "exit code $?"; echo "uptime $(uptime)"; } 2>&1 \
        | python3 "$HERE/../PYCMP-005/redact.py" | tee "$OUT/live-run1.log" ;;
again)  # the second pass over the apps of a first pass (TAG printed by the first pass), after their usage reached the controllers
    export NCA_ENDPOINT="https://$LIVE_SUBNET_PREFIX.12:7400" NCA_API_KEY="$(cat "$HOME/nca123/live-$LIVE_PREFIX/api_key")" \
           NCA_FIXTURE_IMAGE="$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable"
    mkdir -p "$OUT/run2"
    { echo "uptime $(uptime)"; echo "commit $(git rev-parse HEAD)"; python3 "$HERE/live.py" "$OUT/run2" --again "${2:?TAG}"; echo "exit code $?"; echo "uptime $(uptime)"; } 2>&1 \
        | python3 "$HERE/../PYCMP-005/redact.py" | tee "$OUT/live-run2.log" ;;
clean) ~/nca123/bin/live clean ;;
*) echo "usage: run.sh up|scripted|control|live|again TAG|clean" >&2; exit 2 ;;
esac
