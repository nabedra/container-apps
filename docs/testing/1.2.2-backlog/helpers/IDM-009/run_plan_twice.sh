#!/usr/bin/env bash
# IDM-009, simulated part. Usage: run_plan_twice.sh product|mutant OUT_FILE
# Applies plan-twice.patch (the test) to the shared warm tree ~/nca123/mut at commit 468cc045, for "mutant" also
# mutant-recreate-all.patch (the one-line control), runs the test with 1,000 seeds, and resets the tree. The
# product tree of the clone is never touched. One build at a time: the lock is the one of ~/nca123/bin/mutant.
set -u
MODE=${1:?product|mutant}
OUT=$(realpath -m "${2:?out file}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REF=468cc045
mkdir -p "$(dirname "$OUT")"
exec 9>/tmp/nca123-mutant.lock
flock 9
cd ~/nca123/mut || exit 2
git fetch -q origin
git checkout -q -f --detach "$REF"
git clean -fdq -e .run -e target
trap 'git -C ~/nca123/mut checkout -q -f; git -C ~/nca123/mut clean -fdq -e .run -e target' EXIT
{
  echo "mode $MODE; commit $(git rev-parse HEAD); load $(cut -d' ' -f1-3 /proc/loadavg)"
  git apply "$HERE/plan-twice.patch" || exit 3
  if [ "$MODE" = mutant ]; then git apply "$HERE/mutant-recreate-all.patch" || exit 3; fi
  git status --short
  cd daemon
  # 9>&-: a build's helper processes must not inherit the lock.
  IDM009_SEEDS=${IDM009_SEEDS:-1000} CARGO_BUILD_JOBS=8 ~/nca123/bin/cg test --locked --lib idm009_plan_twice -- --nocapture 9>&-
  echo "cargo test exit $?"
  echo "load $(cut -d' ' -f1-3 /proc/loadavg)"
} >"$OUT" 2>&1
tail -25 "$OUT"
