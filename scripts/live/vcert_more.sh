#!/usr/bin/env bash
# Extra machine handling for vcert_more.py (VCERT-005 restore): a fresh fourth machine in the same
# prefix as scripts/live/vcert.sh's three. vcert.sh stays the owner of m1, m2 and m3.
#
#   vcert_more.sh m4 NCA_BIN WORK     start m4 (fresh, nca installed, not initialised)
#   vcert_more.sh down WORK           remove m4, then everything vcert.sh down removes
#
# Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX (as vcert.sh).
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ACTION=${1:?m4|down}
if [ "$ACTION" = m4 ]; then
	NCA_BIN=${2:?path of the nca binary}
	WORK=${3:?work directory}
else
	WORK=${2:?work directory}
fi
export NCA_BIN
LOG=$WORK/live.log
LIVE_PREFIX=${LIVE_PREFIX:-nca-vcert}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240}
LIVE_MACHINES=3
# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGES=(busybox:stable "$CADDY_IMAGE" "$RESOLVER_IMAGE")

case $ACTION in
m4)
	MACHINES=(m4)
	pull_and_save_images || exit 1
	start_machines || exit 1
	prepare_machines || exit 1
	rm -f "$WORK/images.tar"
	mx m4 nca install >>"$LOG" 2>&1 || { echo "nca install on m4 failed" >&2; exit 1; }
	wait_until 60 "socket on m4" mx m4 test -S /run/nca/nca.sock || exit 1
	;;
down)
	docker rm -f "$(ctr m4)" >/dev/null 2>&1 || true
	docker volume rm "$(ctr m4)-docker" >/dev/null 2>&1 || true
	exec bash "$HERE/vcert.sh" down "$WORK"
	;;
*) echo "usage: vcert_more.sh m4 NCA_BIN WORK | down WORK" >&2; exit 2 ;;
esac
