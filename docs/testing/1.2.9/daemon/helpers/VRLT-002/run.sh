#!/usr/bin/env bash
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
export LIVE_PREFIX=${LIVE_PREFIX:-nca-vrlt002} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.202}
export LIVE_MACHINES=4 NCA_BIN=$(realpath "$1")
out=$(mkdir -p "$2" && realpath "$2")
WORK=$(mktemp -d)
LOG=$WORK/fixture.log
source "$HERE/lib.sh"
LIVE_IMAGE=nca-live-machine:1
LIVE_IMAGES=(busybox:stable)
cleanup() {
  for m in "${MACHINES[@]}"; do docker unpause "$(ctr "$m")" >/dev/null 2>&1 || true; done
  teardown
  rm -rf "$WORK"
}
trap cleanup EXIT
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$out/binary.sha256"
pull_and_save_images
start_machines
prepare_machines
PYTHONPATH="$ROOT/sdk/python/src" python3 -u "$here/check.py" "$out"
