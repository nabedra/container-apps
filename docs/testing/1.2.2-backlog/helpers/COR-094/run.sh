#!/usr/bin/env bash
# COR-094 live run. Usage: run.sh OUT_DIR [check.py arguments]   (the cluster must be up: live prepare && live enroll)
# Without arguments: the 20 seeds and then the live part, about 35 minutes. Bounds in seconds are judged: run it on a
# quiet host (the check waits for a 1-minute load below 8). Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE
# (defaults below); NCA_BIN names the binary of the cluster. Writes only below OUT_DIR. Prints no key.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor094} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t11}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
shift
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src PYTHONDONTWRITEBYTECODE=1
BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
{ echo "start $(uptime)"; sha256sum "$BIN"; "$BIN" --version
  for m in m1 m2 m3 m4; do docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | sed "s|^|$m |"; done
  echo "cpus $(nproc) kernel $(uname -r) docker $(docker version --format '{{.Server.Version}}') memory $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB"
  for m in m1 m2 m3 m4; do echo "$m inner docker $(docker exec "$LIVE_PREFIX-$m" docker version --format '{{.Server.Version}}')"; done; } >"$OUT/host.txt"
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep 'wg could not configure' >/dev/null; then
  echo "runner without WireGuard" | tee -a "$OUT/host.txt"
  exit 97
fi
python3 "$HERE/check.py" "$OUT" "$@" 2>&1 | tee "$OUT/stdout.log" | cut -c1-700
rc=${PIPESTATUS[0]}
{ echo "end $(uptime)"; echo "check exit $rc"; } >>"$OUT/host.txt"
exit "$rc"
