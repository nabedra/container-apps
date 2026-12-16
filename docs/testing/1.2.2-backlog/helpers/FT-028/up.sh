#!/usr/bin/env bash
# FT-028: a fresh cluster of the fixture, four Docker machines: m1 (init, ingress), m2 and m4 controllers, m3 worker
# (m2 is also an ingress machine; no traffic goes through it). Usage: up.sh [clean]   NCA_BIN selects the binary.
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft028} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.251} LIVE_CLONE=${LIVE_CLONE:-t}
if [ "${1:-}" = clean ]; then ~/nca123/bin/live clean; exit; fi
echo "binary ${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}"; sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}"
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
