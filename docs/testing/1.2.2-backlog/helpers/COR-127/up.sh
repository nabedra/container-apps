#!/usr/bin/env bash
# Brings up the COR-127 cluster: four machines (controllers m1, m2 with ingress, m4; worker m3).
# Usage: up.sh [NCA_BIN]   NCA_BIN defaults to the 1.2.2 binary ~/nca123/rel/nca-b1112ce3.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor127} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.254} LIVE_CLONE=${LIVE_CLONE:-t16}
export NCA_BIN=${1:-$HOME/nca123/rel/nca-b1112ce3}
uptime
sha256sum "$NCA_BIN" | cut -c1-16
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
uptime
