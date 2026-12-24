#!/usr/bin/env bash
# COR-104 negative control on a GitHub runner: builds the daemon with started-once.patch (`run.started` once per run),
# brings up a cluster of it and runs the same check. Exits with the check's status, so a control that works is red.
# Usage: bash control.sh OUT_DIR      (SEEDS="99" for a shake-out; LIVE_* as for run.sh)
set -euo pipefail
OUT=${1:?usage: control.sh OUT_DIR}
# It patches the checkout it runs in, so it runs on a throw-away runner only.
[ -n "${GITHUB_ACTIONS:-}" ] || { echo "control.sh runs on a GitHub runner only" >&2; exit 2; }
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
mkdir -p "$OUT"
git -C "$ROOT" apply "$HERE/started-once.patch"
git -C "$ROOT" diff --stat | tee "$OUT/mutant.txt"
(cd "$ROOT/daemon" && cargo build --release --locked)
install -m 0755 "$ROOT/daemon/target/release/nca" "$HOME/nca123/rel/mut-COR-104"
git -C "$ROOT" checkout -- daemon/src/state/decl_cron.rs
sha256sum "$HOME/nca123/rel/mut-COR-104" | tee -a "$OUT/mutant.txt"
export NCA_BIN=$HOME/nca123/rel/mut-COR-104
~/nca123/bin/live prepare
~/nca123/bin/live enroll
bash "$HERE/run.sh" "$OUT"
