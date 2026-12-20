#!/usr/bin/env bash
# COR-319, in-process half. Usage: run-sim.sh OUT_DIR [--control]   (COR319_SETTLE_MS, default 5000, is the scaled usage_settle)
# Copies cor319_collect.rs into daemon/tests for the run and removes it afterwards. Not a repository test.
# With --control the same collector runs on a COPY of daemon/ patched with meter-from-readiness.patch (the product tree
# is never patched); the copy is built with the clone's own cargo target directory.
# Writes OUT_DIR/raw.jsonl and judges it with analyze.py.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
CONTROL=${2:-}
mkdir -p "$OUT"
export COR319_OUT=$OUT
# The nodes keep their data under TMPDIR (/tmp is a small tmpfs). Removed at the end.
export TMPDIR=$OUT/tmp
mkdir -p "$TMPDIR"
uptime >"$OUT/uptime-start.txt"
git -C "$ROOT" rev-parse HEAD >"$OUT/commit.txt"
if [ "$CONTROL" = "--control" ]; then
    M=$ROOT/.run/mut319
    rm -rf "$M"; mkdir -p "$M/daemon"
    cp -rL "$ROOT/daemon/Cargo.toml" "$ROOT/daemon/Cargo.lock" "$ROOT/daemon/src" "$ROOT/daemon/tests" "$M/daemon/"
    [ -d "$ROOT/daemon/benches" ] && cp -rL "$ROOT/daemon/benches" "$M/daemon/"
    [ -f "$ROOT/daemon/build.rs" ] && cp -L "$ROOT/daemon/build.rs" "$M/daemon/"
    patch -p1 -d "$M" <"$HERE/meter-from-readiness.patch" | tee "$OUT/patch.log"
    diff -ru "$ROOT/daemon/src" "$M/daemon/src" >"$OUT/mutant-vs-product.diff"
    cp "$HERE/cor319_collect.rs" "$M/daemon/tests/cor319_collect.rs"
    export CARGO_TARGET_DIR=$ROOT/daemon/target
    cd "$M/daemon"
else
    cp "$HERE/cor319_collect.rs" "$ROOT/daemon/tests/cor319_collect.rs"
    trap 'rm -f "$ROOT/daemon/tests/cor319_collect.rs"' EXIT
    cd "$ROOT/daemon"
fi
~/nca123/bin/cg test --locked --features integration-faults --test cor319_collect -- --nocapture --test-threads=1 >"$OUT/sim.log" 2>&1
echo "exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
rm -f "$ROOT/daemon/tests/cor319_collect.rs"
rm -rf "$TMPDIR" "$ROOT/.run/mut319"
cd "$ROOT" && { git status --short; git diff --stat; } >"$OUT/git-status-after.txt"
tail -5 "$OUT/sim.log"
python3 "$HERE/analyze.py" "$OUT" ${CONTROL:+--control} >"$OUT/analyze.log" 2>&1
echo "analyze exit $?" >>"$OUT/exit.txt"
cut -c1-600 "$OUT/analyze.log"
