#!/usr/bin/env bash
# Usage: run.sh <nca binary> <output dir>   (run from the clone root, cluster up as in RULES.md)
# Env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE as for ~/nca123/bin/live.
set -euo pipefail
bin=$1 out=$2
here=$(cd "$(dirname "$0")" && pwd)
export NCA_ADMIN_KEY=$(~/nca123/bin/live key)
export NCA_ENDPOINT=https://${LIVE_SUBNET_PREFIX}.11:7400
export NCA_REGISTRY_IMAGE=${LIVE_SUBNET_PREFIX}.29:5000/live/busybox:stable
uptime >"$out.uptime" 2>/dev/null || true
python3 -I "$here/check.py" --bin "$bin" --out "$out"
