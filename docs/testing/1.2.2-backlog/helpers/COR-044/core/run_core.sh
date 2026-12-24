#!/usr/bin/env bash
# COR-044, simulated part. Usage: run_core.sh product|mutant OUT_FILE
# Applies add-module.patch and cor044_placement.rs to the shared warm tree ~/nca123/mut at commit 73ec2a73 (for "mutant"
# also ../ignore-disk-size.patch), runs the test with 1,000 seeds, and resets the tree. The product tree of the clone is
# never touched. One build at a time: the lock is the one of ~/nca123/bin/mutant. Always on the laptop.
set -u
MODE=${1:?product|mutant}
OUT=$(realpath -m "${2:?out file}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REF=73ec2a73
mkdir -p "$(dirname "$OUT")"
exec 9>/tmp/nca123-mutant.lock
flock 9
cd ~/nca123/mut || exit 2
git fetch -q origin
git checkout -q -f --detach "$REF"
git clean -fdq -e .run -e target
trap 'git -C ~/nca123/mut checkout -q -f; git -C ~/nca123/mut clean -fdq -e .run -e target' EXIT
{
  echo "mode $MODE; commit $(git rev-parse HEAD); uptime $(uptime)"
  git apply "$HERE/add-module.patch" || exit 3
  cp "$HERE/cor044_placement.rs" daemon/src/scheduler/cor044_placement.rs || exit 3
  if [ "$MODE" = mutant ]; then git apply "$HERE/../ignore-disk-size.patch" || exit 3; fi
  git status --short
  cd daemon
  # 9>&-: a build's helper processes must not inherit the lock.
  COR044_SEEDS=${COR044_SEEDS:-1000} CARGO_BUILD_JOBS=8 nice -n 19 ~/nca123/bin/cg test --locked --lib cor044_placement -- --nocapture 9>&-
  echo "cargo test exit $?"
  echo "uptime $(uptime)"
} >"$OUT" 2>&1
tail -25 "$OUT"
