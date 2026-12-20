#!/usr/bin/env bash
# Part B (SDK and daemon half): partb.py once against the cluster of cluster.sh, SDK of this clone, python3 (3.14).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
S=$LIVE_SUBNET_PREFIX
mkdir -p "$UC_OUT/partb"
export NCA_ENDPOINT=https://$S.12:7400 NCA_API_KEY=$(cat "$UC_WORK/api_key") NCA_FIXTURE_IMAGE=$S.29:5000/live/busybox:stable
export PYTHONPATH="$UC_REPO/sdk/python/src" PYTHONDONTWRITEBYTECODE=1
echo "uptime start: $(uptime)" >"$UC_OUT/partb/uptime.txt"
python3 -B "$HERE/partb.py" --out "$UC_OUT/partb" 2>&1 | python3 "$UC_REPO/docs/testing/1.2.2-backlog/helpers/PYCMP-005/redact.py" >"$UC_OUT/partb/partb.log"
echo "partb exit ${PIPESTATUS[0]}" | tee -a "$UC_OUT/partb/uptime.txt"
echo "uptime end: $(uptime)" >>"$UC_OUT/partb/uptime.txt"
cat "$UC_OUT/partb/partb.log" | cut -c1-600
