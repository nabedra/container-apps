#!/usr/bin/env bash
# PYCOR-031. Usage: bash run.sh up | scripted | control | live | livecontrol | clean
#   up           3 controllers + 1 worker on nca-99c364ed (prefix nca-bl-pycor031, subnet 172.31.235)
#   scripted     scripted.py on the SDK of this clone (no cluster needed)
#   control      scripted.py on a copy of the SDK whose prices= also deploys the sheet (must fail)
#   live         live.py against the cluster (setup, usage, wait for the rows to settle, the comparisons)
#   livecontrol  live.py against the cluster with the same mutant SDK (must fail the NotFoundError check)
#   clean        remove the cluster and the mutant
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-031"
export LIVE_PREFIX=nca-bl-pycor031 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t2 NCA_BIN=$HOME/nca123/rel/nca-99c364ed
MUT="$HOME/nca123/rel/mut-PYCOR-031"   # the SDK mutant: a patched copy of sdk/python/src (no Rust build)
mkdir -p "$OUT"
cd "$REPO"
live_env() {
    export NCA_ENDPOINT="https://$LIVE_SUBNET_PREFIX.12:7400" NCA_API_KEY="$(cat "$HOME/nca123/live-$LIVE_PREFIX/api_key")" \
           NCA_FIXTURE_IMAGE="$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable" LIVE_SUBNET_PREFIX LIVE_PREFIX
}
case "${1:-}" in
up)
    { echo "uptime $(uptime)"; sha256sum "$NCA_BIN" | cut -c1-8; ~/nca123/bin/live prepare && ~/nca123/bin/live enroll; echo "uptime $(uptime)"; } 2>&1 | tee "$OUT/up.log" ;;
scripted) python3 "$HERE/scripted.py" 2>&1 | tee "$OUT/scripted-run1.log" ;;
control) bash "$HERE/negctl.sh" scripted ;;
mutant) bash "$HERE/negctl.sh" make ;;
live)
    live_env
    { echo "uptime $(uptime)"; echo "commit $(git rev-parse HEAD)"; python3 "$HERE/live.py" "$OUT/live"; echo "exit code $?"; echo "uptime $(uptime)"; } 2>&1 \
        | python3 "$HERE/../PYCMP-005/redact.py" | tee "$OUT/live-run1.log" ;;
livecontrol)
    live_env
    export NCA_SDK_SRC="$MUT/src"
    mkdir -p "$OUT/control"
    TAG="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag"])' "$OUT/live/live-result.json")"
    { echo "uptime $(uptime)"; echo "SDK $NCA_SDK_SRC"; python3 "$HERE/live.py" "$OUT/control" --control "$TAG"; echo "exit code $?"; echo "uptime $(uptime)"; } 2>&1 \
        | python3 "$HERE/../PYCMP-005/redact.py" | tee "$OUT/live-control.log" ;;
clean) ~/nca123/bin/live clean; rm -rf "$MUT" "$HOME/nca123/live-$LIVE_PREFIX" ;;
*) echo "usage: run.sh up|scripted|control|mutant|live|livecontrol|clean" >&2; exit 2 ;;
esac
