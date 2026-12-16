#!/usr/bin/env bash
# COR-125, simulated half. Usage: run-sim.sh OUT_DIR   (COR125_SEEDS="1,2" limits the seeds; default 1..20)
# Copies cor125_status.rs into daemon/tests for the run and removes it afterwards. Not a repository test.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
uptime >"$OUT/uptime-start.txt"
git -C "$ROOT" rev-parse HEAD >"$OUT/commit.txt"
cp "$HERE/cor125_status.rs" "$ROOT/daemon/tests/cor125_status.rs"
trap 'rm -f "$ROOT/daemon/tests/cor125_status.rs"' EXIT
cd "$ROOT/daemon"
~/nca123/bin/cg test --locked --features integration-faults --test cor125_status -- --nocapture --test-threads=1 >"$OUT/sim.log" 2>&1
echo "exit $?" >"$OUT/exit.txt"
uptime >"$OUT/uptime-end.txt"
rm -f "$ROOT/daemon/tests/cor125_status.rs"
git -C "$ROOT" status --short >"$OUT/git-status-after.txt"
tail -5 "$OUT/sim.log"
