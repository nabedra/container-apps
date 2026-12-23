#!/usr/bin/env bash
# VLINK-007, the counted parts on the build under test. The cluster is up (README of this check:
# EXPECTED.md) and the app is deployed (`run.py OUT deploy`). `run.sh OUT`, from the clone's root.
set -e
export FIX_PREFIX=${FIX_PREFIX:-nca-l7} FIX_SUBNET=${FIX_SUBNET:-172.31.187} PYTHONDONTWRITEBYTECODE=1
H=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$H/../../shared
eval "$(bash "$S/cluster.sh" env)"
OUT=${1:?output directory}
mkdir -p "$OUT"
[ ! -x "$HOME/nca127/bin/quiet" ] || "$HOME/nca127/bin/quiet" on
bash "$S/cluster.sh" fw delay 25
python3 -u "$H/run.py" "$OUT" netem direct atonce idle_atonce to_hold hold idle_hold netem
