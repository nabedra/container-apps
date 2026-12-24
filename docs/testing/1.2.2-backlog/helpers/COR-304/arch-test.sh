#!/usr/bin/env bash
# COR-304: in-process architecture check with injected host probes. Applies arch-probe-test.patch
# (test-only: a #[cfg(test)] module appended to daemon/src/machine/facts.rs) to a detached checkout
# of the product commit in the shared warm tree, behind the shared lock, and runs its tests once.
# Usage: arch-test.sh OUTFILE [REF]     (REF defaults to d5f7f1a8)
set -u
here=$(cd "$(dirname "$0")" && pwd)
out=$(realpath -m "$1"); ref=${2:-d5f7f1a8}
exec 9>/tmp/nca123-mutant.lock; flock 9
cd ~/nca123/mut || exit 2
git fetch -q origin; git checkout -q -f --detach "$ref"; git clean -fdq -e .run -e target
trap 'git -C ~/nca123/mut checkout -q -f' EXIT
{
  echo "ref $(git rev-parse HEAD); uptime: $(uptime)"
  git apply --verbose "$here/arch-probe-test.patch"
  git diff --stat
  cd daemon
  CARGO_BUILD_JOBS=4 nice -n 19 ~/nca123/bin/cg test --lib --locked cor304 -- --nocapture --test-threads=1 9>&-
  echo "cargo exit ${PIPESTATUS[0]}"
  echo "uptime: $(uptime)"
} >"$out" 2>&1
tail -25 "$out"
