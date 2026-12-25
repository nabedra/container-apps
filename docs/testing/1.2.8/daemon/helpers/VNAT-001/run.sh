#!/usr/bin/env bash
# VNAT-001: local daemon timer and simulated EC2 worker launches; no AWS account.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
FIXTURE=$ROOT/docs/testing/1.2.7/shared/live-one.sh
BINARY=${1:?candidate binary}
PYTHON=${2:?python with botocore installed}
export LIVE_PREFIX=${LIVE_PREFIX:-nca128-vnat1}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.227}
export NO_PROXY="$LIVE_SUBNET_PREFIX.11,$LIVE_SUBNET_PREFIX.29,localhost,127.0.0.1"
export no_proxy="$NO_PROXY"
export AWS_EC2_METADATA_DISABLED=true
export PYTHONPATH="$ROOT/sdk/python/src:$ROOT/aws-handler"
WORK=${VNAT_WORK:-$HOME/.cache/nca-testing/$LIVE_PREFIX}
umask 077
mkdir -p "$WORK"
echo "Candidate commit: $(git -C "$ROOT" rev-parse HEAD)"
sha256sum "$BINARY"
"$PYTHON" "$HERE/check.py" simulate
trap 'bash "$FIXTURE" down "$WORK"' EXIT
bash "$FIXTURE" up "$BINARY" "$WORK"
# Timed check must start below the repository's load ceiling.
while ! "$PYTHON" -c 'import os,sys; print("one-minute load", os.getloadavg()[0], flush=True); sys.exit(os.getloadavg()[0] >= 8)'; do
    sleep 15
done
"$PYTHON" "$HERE/check.py" live --host "$LIVE_SUBNET_PREFIX.11" \
    --key-file "$WORK/api_key" --image "$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable"
