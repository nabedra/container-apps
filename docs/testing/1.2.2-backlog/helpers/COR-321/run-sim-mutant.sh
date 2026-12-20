#!/usr/bin/env bash
# COR-321, the in-process check against the negative control: a COPY of daemon/ (never the product tree) patched with
# meter-only-while-a-pod-runs.patch, built with the clone's own cargo target directory (another crate path, own artifacts).
# usage: run-sim-mutant.sh OUT_DIR      (judge it with analyze.py OUT_DIR)
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
M=$ROOT/.run/mut
rm -rf "$M"; mkdir -p "$M/daemon" "$OUT"
cp -rL "$ROOT/daemon/Cargo.toml" "$ROOT/daemon/Cargo.lock" "$ROOT/daemon/src" "$ROOT/daemon/tests" "$M/daemon/"
patch -p1 -d "$M" <"$HERE/meter-only-while-a-pod-runs.patch" | tee "$OUT/patch.log"
diff -ru "$ROOT/daemon/src" "$M/daemon/src" >"$OUT/mutant-vs-product.diff"
cp "$HERE/cor321_collect.rs" "$M/daemon/tests/cor321_collect.rs"
export COR321_OUT=$OUT TMPDIR=$OUT/tmp CARGO_TARGET_DIR=$ROOT/daemon/target
mkdir -p "$TMPDIR"
git -C "$ROOT" rev-parse HEAD >"$OUT/commit.txt"
uptime >"$OUT/uptime-start.txt"
cd "$M/daemon"
~/nca123/bin/cg test --locked --features integration-faults --test cor321_collect -- --nocapture --test-threads=1 >"$OUT/sim.log" 2>&1
echo "exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
rm -rf "$TMPDIR" "$M"
cd "$ROOT" && { git status --short; git diff --stat; } >"$OUT/git-status-after.txt"
tail -5 "$OUT/sim.log"
