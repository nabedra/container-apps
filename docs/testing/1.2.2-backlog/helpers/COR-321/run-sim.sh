#!/usr/bin/env bash
# COR-321, in-process half. Usage: run-sim.sh OUT_DIR   (COR321_SETTLE_MS, default 5000, is the scaled usage_settle)
# Copies cor321_collect.rs into daemon/tests for the run and removes it afterwards. Not a repository test.
# Writes OUT_DIR/raw.jsonl; judge it with analyze.py.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
export COR321_OUT=$OUT
# The nodes keep their data under TMPDIR: /tmp is a 12 GB tmpfs, and a 10 GiB volume plus the ephemeral
# volumes of a pod must fit the disk a machine reports. Removed at the end.
export TMPDIR=$OUT/tmp
mkdir -p "$TMPDIR"
uptime >"$OUT/uptime-start.txt"
git -C "$ROOT" rev-parse HEAD >"$OUT/commit.txt"
cp "$HERE/cor321_collect.rs" "$ROOT/daemon/tests/cor321_collect.rs"
trap 'rm -f "$ROOT/daemon/tests/cor321_collect.rs"' EXIT
cd "$ROOT/daemon"
~/nca123/bin/cg test --locked --features integration-faults --test cor321_collect -- --nocapture --test-threads=1 >"$OUT/sim.log" 2>&1
echo "exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
rm -f "$ROOT/daemon/tests/cor321_collect.rs"
rm -rf "$TMPDIR"
git -C "$ROOT" status --short >"$OUT/git-status-after.txt"
tail -5 "$OUT/sim.log"
