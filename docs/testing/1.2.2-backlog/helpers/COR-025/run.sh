#!/usr/bin/env bash
# Usage: run.sh OUT_DIR   (from the clone root, which holds docs/api/v3.md; the cluster of `live prepare && live enroll` is up)
# Env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE as for ~/nca123/bin/live; NCA_BIN, else ~/nca123/rel/CURRENT.
# COR025_CONTROL=1: the binary is the mutant of control.patch; only the phases that read and print run.
# COR025_N: items of each kind (23; smaller only to shake the harness out).
#
# fixtures.py gives the cluster 23 items of every listable kind, then check.py runs once: enumeration, counts, reads,
# reads through small pages, local commands, the same reads as text, streams, broken streams and, last, the
# state-changing commands on disposable objects (this destroys machine 3).
set -euo pipefail
mkdir -p "$1"
out=$(realpath "$1")
here=$(cd "$(dirname "$0")" && pwd)
work=$HOME/nca123/live-$LIVE_PREFIX/run
bin=$(realpath "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}")
phases=enumerate,counts,reads,pages,local,text,streams,breaks,state
if [ "${COR025_CONTROL:-}" = 1 ]; then phases=enumerate,counts,reads,pages,local,text; fi
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q 'wg could not configure'; then
  echo 'runner without WireGuard' | tee "$out/runner.txt"
  exit 97
fi
python3 -I -c 'import cryptography' 2>/dev/null || sudo apt-get install -y -qq python3-cryptography >/dev/null
rm -rf "$work"
mkdir -p "$work"
{
  sha256sum "$bin"
  "$bin" --version
  git rev-parse HEAD
  nproc
  grep -E 'MemTotal' /proc/meminfo
  uname -r
  docker version --format 'docker {{.Server.Version}}'
  python3 --version
  curl --version | head -1
  uptime
} 2>&1 | tee "$out/host.log"
python3 -I "$here/fixtures.py" --bin "$bin" --work "$work" 2>&1 | tee "$out/fixtures.log"
uptime | tee -a "$out/host.log"
rc=0
python3 -I "$here/check.py" --bin "$bin" --work "$work" --out "$out" --doc docs/api/v3.md --phases "$phases" 2>&1 |
  tee "$out/check.log" || rc=$?
uptime | tee -a "$out/host.log"
gzip -f "$out/runs.jsonl" "$out/commands.json" 2>/dev/null || true
echo "check exit $rc" | tee "$out/result.txt"
exit "$rc"
