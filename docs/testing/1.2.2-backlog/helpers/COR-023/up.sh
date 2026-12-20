#!/usr/bin/env bash
# Brings up the COR-023 cluster: four machines (controllers m1, m2 with ingress, m4; worker m3), the binary of NCA_BIN.
# Usage: up.sh [NCA_BIN]   NCA_BIN defaults to ~/nca123/rel/nca-2b0f1eaa.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor023} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${1:-$HOME/nca123/rel/nca-2b0f1eaa}
uptime
sha256sum "$NCA_BIN" | cut -c1-16
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
uptime
