#!/usr/bin/env bash
# COR-047, scheduler-core part. Usage: run_core.sh product|mutant OUT_FILE [REF]
# Applies scheduler-core.patch (the test module) to the shared warm tree ~/nca123/mut at REF (default 73ec2a73), for
# "mutant" also ignore-architecture.patch (the negative control), runs the tests with COR047_SEEDS (default 2000), and
# resets the tree. The product tree of the clone is never touched. One build at a time: the lock is the one of
# ~/nca123/bin/mutant.
set -u
MODE=${1:?product|mutant}
OUT=$(realpath -m "${2:?out file}")
REF=${3:-73ec2a73}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mkdir -p "$(dirname "$OUT")"
exec 9>/tmp/nca123-mutant.lock
flock 9
cd ~/nca123/mut || exit 2
git fetch -q origin
git checkout -q -f --detach "$REF"
git clean -fdq -e .run -e target
trap 'git -C ~/nca123/mut checkout -q -f; git -C ~/nca123/mut clean -fdq -e .run -e target' EXIT
{
  echo "mode $MODE; commit $(git rev-parse HEAD); load $(cut -d' ' -f1-3 /proc/loadavg); seeds ${COR047_SEEDS:-2000}"
  git apply "$HERE/scheduler-core.patch" || exit 3
  if [ "$MODE" = mutant ]; then git apply "$HERE/ignore-architecture.patch" || exit 3; fi
  git status --short
  cd daemon
  # 9>&-: a build's helper processes must not inherit the lock.
  COR047_SEEDS=${COR047_SEEDS:-2000} CARGO_BUILD_JOBS=8 nice -n 19 ~/nca123/bin/cg test --locked --lib cor047 -- --nocapture --test-threads=1 9>&-
  echo "cargo test exit $?"
  echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
} >"$OUT" 2>&1
tail -40 "$OUT"
