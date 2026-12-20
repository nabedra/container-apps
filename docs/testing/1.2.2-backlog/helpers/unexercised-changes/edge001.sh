#!/usr/bin/env bash
# PYEDGE-001's live check.py once, SDK of this clone, python3.11 (the version of the recorded run), against the cluster of
# cluster.sh (whose admin certificate names $UC_HOSTNAME). Adds one line to /etc/hosts with sudo (cluster.sh down removes it).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
H="$UC_REPO/docs/testing/1.2.2-backlog/helpers"
SUB=$LIVE_SUBNET_PREFIX
OUT=$UC_OUT/pyedge001
mkdir -p "$OUT"
grep -q " $UC_HOSTNAME\$" /etc/hosts || echo "$SUB.12 $UC_HOSTNAME" | sudo tee -a /etc/hosts >/dev/null
cd "$UC_REPO"
export NCA_API_KEY="$(cat "$UC_WORK/api_key")"   # read by redact.py too; never printed
{
    echo "uptime $(uptime)"
    NCA_ENDPOINT="https://$UC_HOSTNAME:7400" NCA_ENDPOINT_IP="https://$SUB.12:7400" NCA_ENDPOINT_2="https://$SUB.14:7400" \
        NCA_FIXTURE_IMAGE="$SUB.29:5000/live/busybox:stable" \
        PYEDGE1_HOSTNAME="$UC_HOSTNAME" PYEDGE1_EXPECTED="$H/PYCOR-012/expected.txt" PYEDGE1_PROCESS_NAME=check.py \
        PYTHONPATH="$UC_REPO/sdk/python/src" PYTHONDONTWRITEBYTECODE=1 "$HOME/.local/bin/python3.11" -u "$H/PYEDGE-001/check.py" t "$OUT"
    echo "exit $?"
    echo "uptime $(uptime)"
} 2>&1 | python3 "$H/PYCMP-005/redact.py" | tee "$OUT/run.log" | tail -40 | cut -c1-400
