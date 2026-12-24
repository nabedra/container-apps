#!/usr/bin/env bash
# minutes: 45
# timed: yes
# PERF-018: written anew (the 1.0.0 driver spoke an API that is gone). Three controllers of the 1.2.5 fixture,
# m1 the ingress machine, both pods on m2 and m3, oha from a fourth container; then the proxy alone on m1.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
export FIX_PREFIX=nca-p18 FIX_SUBNET=172.31.164 FIX_WORK=$HOME/nca127/live-nca-p18
SHARED=docs/testing/1.2.5/daemon/helpers/shared
docker pull -q python:3.11-slim-bookworm >/dev/null
curl -sSfL --max-time 300 -o "$HOME/oha" https://github.com/hatoo/oha/releases/download/v1.9.0/oha-linux-amd64 &&
    chmod 755 "$HOME/oha" || { echo "NOT OBSERVED oha could not be fetched"; exit 1; }
trap 'bash "$SHARED/cluster.sh" down' EXIT
bash "$SHARED/cluster.sh" up --binary "$NCA_BIN" --controllers 3 --workers 0 </dev/null || exit 1
for m in m2 m3; do
    address=$(bash "$SHARED/cluster.sh" ip "$m"):7400
    id=$(bash "$SHARED/cluster.sh" cli m1 machines </dev/null | python3 "$ROOT/scripts/live/lj.py" machine-id "$address")
    bash "$SHARED/cluster.sh" cli m1 machine label "$id" pods=yes </dev/null >/dev/null
done
eval "$(bash "$SHARED/cluster.sh" env)"
timeout 1800 python3 -B "$HELPERS/PERF-018/run.py" "$OUT" "$HOME/oha"
