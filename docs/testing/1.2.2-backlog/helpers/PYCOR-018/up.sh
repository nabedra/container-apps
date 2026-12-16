#!/usr/bin/env bash
# Brings up the PYCOR-018 cluster: four machines (controllers m1, m2 with ingress, m4; worker m3), release nca-99c364ed.
# Usage: up.sh [NCA_BIN]   and   down.sh to remove it.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor018} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${1:-$HOME/nca123/rel/nca-99c364ed}
uptime
sha256sum "$NCA_BIN" | cut -c1-16
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
uptime
