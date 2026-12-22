#!/usr/bin/env bash
# VLINK-006. Usage: run.sh OUT [PATCH]
# Builds vlink006.rs (the harness, see EXPECTED.md) in a scratch copy of the product at REF, plus
# PATCH for a control, and runs the seeds side by side, one process each. The copy lives under the
# clone's git-ignored .run/; no file of the clone changes and no repository test is added.
#   SEEDS="1 2"   default 1..10        REF=<commit>   default 8a44782f
#   SMOKE=1       harness development only (40 writes): no result of it counts
#   BUILD_ONLY=1  build the harness and stop
#   CARGO_TARGET_DIR   default ~/nca127/target-125
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
OUT=$(realpath -m "${1:?out dir}")
PATCH=${2:+$(realpath "$2")}
REF=${REF:-8a44782f}
SEEDS=${SEEDS:-$(seq 1 10)}
CG=$HOME/nca127/bin/cg
QUIET=$HOME/nca127/bin/quiet
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$HOME/nca127/target-125}

name=tree${PATCH:+-control}
TREE=$ROOT/.run/$name
rm -rf "$TREE"
mkdir -p "$TREE" "$OUT"
git -C "$ROOT" archive "$REF" | tar -x -C "$TREE" || exit 2
git -C "$ROOT" rev-parse "$REF" >"$OUT/commit.txt"
if [ -n "$PATCH" ]; then
  patch -p1 -d "$TREE" <"$PATCH" >"$OUT/patch.log" 2>&1 || { cat "$OUT/patch.log"; exit 2; }
  sha256sum "$PATCH" | cut -d' ' -f1 >"$OUT/patch.sha256"
fi
cp "$HERE/vlink006.rs" "$TREE/daemon/tests/vlink006.rs"

"$QUIET" wait
echo "build start: $(uptime)" | tee "$OUT/uptime.txt"
(cd "$TREE/daemon" && "$CG" test --locked --features integration-faults --test vlink006 --no-run) >"$OUT/build.log" 2>&1
rc=$?
BIN=$(sed -n 's/.*Executable tests\/vlink006.rs (\(.*\))$/\1/p' "$OUT/build.log" | tail -1)
if [ "$rc" -ne 0 ] || [ -z "$BIN" ] || grep -q '^error' "$OUT/build.log"; then
  grep -E '^(error|warning: unused)' -A12 "$OUT/build.log" | head -60
  echo "build failed ($rc)"
  exit 2
fi
case $BIN in /*) ;; *) BIN=$TREE/daemon/$BIN ;; esac
sha256sum "$BIN" | cut -d' ' -f1 >"$OUT/harness.sha256"
echo "build end: $(uptime)" | tee -a "$OUT/uptime.txt"
[ -z "${BUILD_ONLY:-}" ] || exit 0

"$QUIET" wait
echo "run start: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/uptime.txt"
declare -A pid
for s in $SEEDS; do
  rm -rf "$OUT/seed-$s"
  mkdir -p "$OUT/seed-$s"
  SEED=$s OUT=$OUT SHARED=$HERE/../shared HERE=$HERE VLINK006_CA=$OUT/seed-$s/secret-pki/ca.crt \
    timeout -k 30 1800 "$BIN" --exact vlink006_seed --nocapture >"$OUT/seed-$s/run.log" 2>&1 &
  pid[$s]=$!
done
: >"$OUT/exit.txt"
for s in $SEEDS; do
  wait "${pid[$s]}"
  echo "seed $s exit $?" | tee -a "$OUT/exit.txt"
done
echo "run end: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/uptime.txt"
# A website left by a process that was killed, and the codes, keys and test CA of the run.
pkill -f "site06.py $OUT/seed-" 2>/dev/null
rm -rf "$OUT"/seed-*/secret-web "$OUT"/seed-*/secret-pki
for s in $SEEDS; do
  grep -a ' OBS .* FALSE ' "$OUT/seed-$s/run.log" | cut -c1-400
  grep -a "end: \|panicked" "$OUT/seed-$s/run.log" | cut -c1-300
done
