#!/usr/bin/env bash
# COR-014, simulated part (the I/O-free scheduler core). Usage: run_sim.sh product|mutant OUT_FILE
# Copies labels_sim.rs to daemon/tests/cor014_labels_sim.rs of the shared warm tree ~/nca123/mut at the product
# commit, for "mutant" also applies prefer-labelled-machine.patch (the control), runs the test with 2,000 seeds
# and resets the tree. The product tree of the clone is never touched. One build at a time: the lock is the
# one of ~/nca123/bin/mutant. COR014_SEEDS lowers the count for a smoke run only.
set -u
MODE=${1:?product|mutant}
OUT=$(realpath -m "${2:?out file}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REF=${COR014_REF:-73ec2a73}
mkdir -p "$(dirname "$OUT")"
exec 9>/tmp/nca123-mutant.lock
flock 9
cd ~/nca123/mut || exit 2
git fetch -q origin
git checkout -q -f --detach "$REF"
git clean -fdq -e .run -e target
trap 'git -C ~/nca123/mut checkout -q -f; git -C ~/nca123/mut clean -fdq -e .run -e target' EXIT
{
  echo "mode $MODE; commit $(git rev-parse HEAD); load $(cut -d' ' -f1-3 /proc/loadavg); $(date -u +%FT%TZ)"
  cp "$HERE/labels_sim.rs" daemon/tests/cor014_labels_sim.rs
  if [ "$MODE" = mutant ]; then git apply "$HERE/prefer-labelled-machine.patch" || exit 3; fi
  git status --short
  cd daemon
  # 9>&-: a build's helper processes must not inherit the lock.
  CARGO_BUILD_JOBS=8 nice -n 19 ~/nca123/bin/cg test --locked --test cor014_labels_sim -- --nocapture 9>&-
  echo "cargo test exit $?"
  echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
} >"$OUT" 2>&1
tail -25 "$OUT"
