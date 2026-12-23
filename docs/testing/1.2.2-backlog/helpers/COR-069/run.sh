#!/usr/bin/env bash
# COR-069 live run. Usage: run.sh [product|mutant] [OUT]; exits with check.py's status (97: runner without WireGuard).
#   mutant: ~/nca123/rel/mut-COR-069 is the daemon (built from adopt-by-pod-and-generation.patch with ~/nca123/bin/mutant; on a
#   GitHub runner, built here when it is not there); case a only.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). SKIP_CLUSTER=1 reuses a running cluster.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t6} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.115} LIVE_CLONE=${LIVE_CLONE:-t6}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:-product}
export OUT=${2:-$HERE/out-$MODE} COR069_MODE=$MODE
[ -n "${2:-}" ] || rm -rf "$OUT"
mkdir -p "$OUT"
if [ "$MODE" = mutant ] && [ "${GITHUB_ACTIONS:-}" = true ] && [ ! -x "$HOME/nca123/rel/mut-COR-069" ]; then
  root=$(git -C "$HERE" rev-parse --show-toplevel); wt=${RUNNER_TEMP:?}/cor069-mutant
  git -C "$root" worktree add -q --detach "$wt" HEAD && git -C "$wt" apply "$HERE/adopt-by-pod-and-generation.patch" || exit 1
  git -C "$wt" diff --stat
  (cd "$wt/daemon" && CARGO_TARGET_DIR="$root/daemon/target" cargo build --release --locked) >"$OUT/build-mutant.log" 2>&1 || { tail -30 "$OUT/build-mutant.log"; exit 1; }
  install -m 0755 "$root/daemon/target/release/nca" "$HOME/nca123/rel/mut-COR-069"
fi
if [ "$MODE" = mutant ]; then export NCA_BIN=$HOME/nca123/rel/mut-COR-069 COR069_CASES=a; fi
export NCA_BIN_USED=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
LIVE=$HOME/nca123/bin/live
if [ "${SKIP_CLUSTER:-}" != 1 ]; then
  "$LIVE" clean >"$OUT/clean.log" 2>&1
  "$LIVE" prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 1; }
  "$LIVE" enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 1; }
  if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep 'wg could not configure' >/dev/null; then
    echo 'runner without WireGuard' | tee "$OUT/wireguard.txt"; exit 97
  fi
fi
sha256sum "$NCA_BIN_USED" >"$OUT/binary.sha256"
echo "RESULT binary: $(cut -c1-64 "$OUT/binary.sha256") $("$NCA_BIN_USED" --version), mode $MODE, commit $(git -C "$HERE" rev-parse HEAD)"
uptime >"$OUT/uptime.txt"
python3 "$HERE/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
cat "$OUT/uptime.txt"
grep -E ' (START|BINARY|HOST|CONFIG|CADENCE|CHECK|DISCARD|TIMES|PROBES|SUMMARY|END) ' "$OUT/run.log" | cut -c1-700
[ "$rc" = 0 ] || tail -20 "$OUT/run.log" | cut -c1-700
exit "$rc"
