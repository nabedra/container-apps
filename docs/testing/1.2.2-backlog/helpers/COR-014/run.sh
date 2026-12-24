#!/usr/bin/env bash
# COR-014, live part. Usage: run.sh OUT_DIR [check.py options]   (the cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE as the note's Rerun section says. Writes only below OUT_DIR.
# Exit 0 when every judged line holds. `--seeds 1 --wave 1` is the run of one seed (the control), `--churn 20` a
# shortened window for a shake-out only.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor014} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [check.py options]}")
shift
mkdir -p "$OUT"
{
  git -C "$HERE" rev-parse HEAD
  uptime
  nproc
  grep MemTotal /proc/meminfo
  uname -r
  docker version --format 'host docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version
  python3 --version
  sha256sum "$(cat "$HOME/nca123/rel/CURRENT")" | cut -d' ' -f1
  # information only (this check sends no traffic between machines): the daemon log line of a runner without WireGuard
  echo "wireguard log line on m1: $(docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager 2>/dev/null | grep -c 'could not configure the local WireGuard')"
} >"$OUT/env.txt" 2>&1
python3 -u "$HERE/check.py" "$OUT" "$@" >"$OUT/stdout.log" 2>&1
rc=$?
tail -n 40 "$OUT/stdout.log" | cut -c1-400
echo "check exit $rc" >"$OUT/exit.txt"
uptime >>"$OUT/env.txt"
exit "$rc"
