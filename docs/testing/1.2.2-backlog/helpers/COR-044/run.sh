#!/usr/bin/env bash
# COR-044 live part. Usage: run.sh OUT_DIR   (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# DIMS (default memory,cpu,disk) selects the dimensions. The simulated part on the scheduler core is core/run_core.sh.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor044} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t3}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime.txt"
{
  echo "nproc $(nproc)"
  grep -E 'MemTotal|MemAvailable' /proc/meminfo
  echo "kernel $(uname -r)"
  echo "docker server $(docker version --format '{{.Server.Version}}' 2>/dev/null)"
  echo "python $(python3 --version 2>&1)"
  df -BG --output=size,avail / | tail -1 | sed 's/^/root fs (size avail) /'
  echo "binary $(sha256sum "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" 2>/dev/null | cut -c1-16) $("${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" --version 2>/dev/null)"
} >"$OUT/env.txt" 2>&1
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
python3 "$HERE/live_check.py" "$OUT" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
echo "live_check exit $rc" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
gzip -f "$OUT/check.log"
exit "$rc"
