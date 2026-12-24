#!/usr/bin/env bash
# Brings up the COR-302 cluster: four machines (controllers m1, m2 with ingress, m4; worker m3), then sets the
# autoscale interval of every machine in its node config (/etc/nca/config.json, see setcfg.sh).
# Usage: up.sh [NCA_BIN]   (NCA_BIN defaults to the binary named in rel/CURRENT)
#   env LEAD_S: autoscale_interval of the controllers in seconds (default 9); WORK_S: of the worker m3 (default 1.2)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor302} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${1:-$(cat ~/nca123/rel/CURRENT)}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
uptime
sha256sum "$NCA_BIN" | cut -c1-16
~/nca123/bin/live prepare && ~/nca123/bin/live enroll || exit 1
bash "$HERE/setcfg.sh" "${LEAD_S:-9}" "${WORK_S:-1.2}" || exit 1
~/nca123/bin/live cli m1 cluster status | head -c 700; echo
uptime
