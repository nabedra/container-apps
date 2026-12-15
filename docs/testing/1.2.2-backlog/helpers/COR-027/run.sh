#!/usr/bin/env bash
# COR-027 live run: prepare the fixture, make the two clusters and the client, run the check once.
#   LIVE_PREFIX=nca-bl-cor027 LIVE_SUBNET_PREFIX=172.31.246 LIVE_CLONE=t8 bash run.sh
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor027} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$HERE"
if [ "${SKIP_SETUP:-}" != 1 ]; then
  ~/nca123/bin/live prepare >/dev/null && bash enroll.sh && bash client.sh || exit 1
fi
python3 check.py out
