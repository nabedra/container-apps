# shellcheck shell=bash
# Shared settings of the SDK live harness (scripts/live/sdk). Sourced by up.sh, down.sh and
# run-tests.sh, never run. It reuses scripts/live/lib.sh (machine containers, waits).
#
# Defaults: prefix nca-w2, subnet 172.31.246.0/24, three controller machines (m1, m2, m3) of
# 2 CPUs and 2 GiB each, one client container (.30), one registry (.40). Override with the
# environment (LIVE_PREFIX, LIVE_SUBNET_PREFIX, W2_WORK) when another agent uses the same host.

SDKH=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HERE=$(cd "$SDKH/.." && pwd) # scripts/live
ROOT=$(cd "$HERE/../.." && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-w2}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246}
export LIVE_CPUS=${LIVE_CPUS:-2}
export LIVE_MEMORY=${LIVE_MEMORY:-2g}
export LIVE_MACHINES=3
# python:3.X-slim-trixie: the same glibc as the machines, so the nca binary runs in the client.
CLIENT_IMAGE=${CLIENT_IMAGE:-python:3.11-slim-trixie}
WORK=${W2_WORK:-/home/dev/nca110/w2-scripts/run}
LOG=$WORK/live.log
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
ENV_FILE=$WORK/live.env # docker --env-file format (KEY=VALUE), mode 0600; holds keys
REG_IP=${LIVE_SUBNET_PREFIX}.40
REG_PORT=5000
PRIVATE_PORT=5001 # the private (login required) entry to the registry, served from the client container
HOSTCTL_PORT=${HOSTCTL_PORT:-9146}
PYHANDLER_IMAGE=${LIVE_PREFIX}-pyhandler:1
mkdir -p "$WORK"

# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"

registry_name() { printf '%s-registry' "$LIVE_PREFIX"; }
# The client container of this harness (lib.sh's ctr client).
client() { docker exec -i "$(ctr client)" "$@"; }
# Everything of this prefix: containers, network, volumes (and the host-side control server).
teardown_all() {
	if [ -f "$WORK/hostctl.pid" ]; then kill "$(cat "$WORK/hostctl.pid")" 2>/dev/null || true; rm -f "$WORK/hostctl.pid"; fi
	docker rm -f "$(registry_name)" >/dev/null 2>&1 || true
	teardown
}
