#!/usr/bin/env bash
# The live part of COR-007, COR-008 and COR-009 on this laptop: prepare three machines, then run live_check.py.
# Usage: live-run.sh LOGFILE     (afterwards: `live clean` with the same variables)
set -euo pipefail
export LIVE_PREFIX=nca-bl-cor007 LIVE_SUBNET_PREFIX=172.31.250 LIVE_CLONE=t17 LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-62699a1a}
HERE=$(cd "$(dirname "$0")" && pwd)
~/nca123/bin/live prepare
python3 "$HERE/live_check.py" "$1"
