#!/usr/bin/env bash
# COR-047, scheduler-core part. Usage: run_core.sh product|mutant OUT_FILE
# Takes a clean copy of the committed tree (git archive; the clone's product tree is never touched), applies
# scheduler-core.patch (the test module) and, for "mutant", ignore-architecture.patch (the negative control), and runs
# the tests with COR047_SEEDS (default 2000). Exit status: that of cargo test.
set -u
MODE=${1:?product|mutant}
OUT=$(realpath -m "${2:?out file}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TOP=$(git -C "$HERE" rev-parse --show-toplevel)
TREE=${COR047_TREE:-$HOME/cor047-core/tree}
export CARGO_TARGET_DIR=${COR047_TARGET:-$HOME/cor047-core/target}
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0
CARGO=cargo
[ -x "$HOME/nca123/bin/cg" ] && CARGO=$HOME/nca123/bin/cg
mkdir -p "$(dirname "$OUT")"
rm -rf "$TREE"
mkdir -p "$TREE"
git -C "$TOP" archive HEAD | tar -x -C "$TREE" || exit 2
cd "$TREE" || exit 2
rc=2
{
  echo "mode $MODE; commit $(git -C "$TOP" rev-parse HEAD); load $(cut -d' ' -f1-3 /proc/loadavg); seeds ${COR047_SEEDS:-2000}"
  git apply --verbose "$HERE/scheduler-core.patch" || exit 3
  if [ "$MODE" = mutant ]; then git apply --verbose "$HERE/ignore-architecture.patch" || exit 3; fi
  cd daemon
  COR047_SEEDS=${COR047_SEEDS:-2000} nice -n 19 "$CARGO" test --locked --lib cor047 -- --nocapture --test-threads=1
  rc=$?
  echo "cargo test exit $rc"
  echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
} >"$OUT" 2>&1
tail -30 "$OUT" | cut -c1-600
exit $rc
