#!/usr/bin/env bash
# Run VLBL-001 in a disposable one-machine cluster using an installed SDK wheel.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
FIXTURE=$ROOT/docs/testing/1.2.7/shared/live-one.sh
BINARY=${1:?candidate binary}
WHEEL=${2:?packaged SDK wheel}
export LIVE_PREFIX=${LIVE_PREFIX:-nca127-vlbl}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.218}
WORK=${VLBL_WORK:-$HOME/.cache/nca-testing/$LIVE_PREFIX}
umask 077
mkdir -p "$WORK"

echo "Candidate commit: $(git -C "$ROOT" rev-parse HEAD)"
sha256sum "$BINARY" "$WHEEL"
python3 -m venv "$WORK/venv"
"$WORK/venv/bin/python" -m pip --disable-pip-version-check install --no-index --force-reinstall "$WHEEL"

trap 'bash "$FIXTURE" down "$WORK"' EXIT
bash "$FIXTURE" up "$BINARY" "$WORK"
"$WORK/venv/bin/python" -I "$HERE/check.py" \
    --host "$LIVE_SUBNET_PREFIX.11" \
    --machine "$LIVE_PREFIX-m1" \
    --key-file "$WORK/api_key" \
    --image "$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable"
