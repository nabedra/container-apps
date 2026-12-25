#!/usr/bin/env bash
# run.sh local|live NCA_BINARY SDK_WHEEL PRIVATE_WORK
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FIXTURE=$(cd "$HERE/../../../.." && pwd)/shared/live-one.sh
PHASE=${1:?local or live}
BINARY=${2:?candidate binary}
WHEEL=${3:?packaged SDK wheel}
WORK=${4:?private work directory}
export LIVE_PREFIX=${LIVE_PREFIX:-nca127-pyrep}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.217}
umask 077
mkdir -p "$WORK"

if [ "$PHASE" = local ]; then
    "${PYTHON:-python3}" -m venv "$WORK/venv"
    "$WORK/venv/bin/python" -m pip install --no-deps --no-index "$WHEEL"
    sha256sum "$WHEEL"
    "$WORK/venv/bin/python" -I "$HERE/check.py" local
elif [ "$PHASE" = live ]; then
    trap 'bash "$FIXTURE" down "$WORK/cluster"' EXIT
    bash "$FIXTURE" up "$BINARY" "$WORK/cluster"
    "$WORK/venv/bin/python" -I "$HERE/check.py" live \
        --endpoint "https://$LIVE_SUBNET_PREFIX.11:7400" \
        --key-file "$WORK/cluster/api_key" \
        --image "$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable"
else
    echo "Expected local or live" >&2
    exit 2
fi
