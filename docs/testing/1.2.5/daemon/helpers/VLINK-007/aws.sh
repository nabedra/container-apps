#!/usr/bin/env bash
# VLINK-007 on a test machine (scripts/aws/check): the counted parts, then those of (1) on the control.
# minutes: 90
# timed: yes
# judged: no
# build: control docs/testing/1.2.5/daemon/helpers/VLINK-007/final/control.patch
set -euo pipefail
here=$(dirname "$0")
export FIX_PREFIX=nca-l7 FIX_SUBNET=172.31.187 PYTHONDONTWRITEBYTECODE=1
trap 'bash "$here/../shared/cluster.sh" down' EXIT
bash "$here/../shared/cluster.sh" up --binary "$NCA_BIN" --controllers 3 --workers 0 --token a >"$RECORD_OUT/up.log" 2>&1
eval "$(bash "$here/../shared/cluster.sh" env)"
out=$RECORD_OUT/v
mkdir -p "$out"
python3 "$here/final/run.py" "$out" deploy
bash "$here/final/run.sh" "$out"
bash "$here/final/control.sh" "$out" "$NCA_BIN_control"
python3 "$here/analyze.py" "$out" | tee "$out/summary.json"
