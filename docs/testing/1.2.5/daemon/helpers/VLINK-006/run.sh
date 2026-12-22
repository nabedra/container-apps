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
# The shared target directory holds artifacts of other trees under the same relative paths, and cargo
# compares only times: without the next two settings it links another tree's library. `touch` makes
# these sources newer than anything built before; a codegen-units value of its own gives this package
# file names that no other tree has (no change of behaviour).
find "$TREE" -type f -exec touch {} +
units=240
[ -z "$PATCH" ] || units=241

"$QUIET" wait
echo "build start: $(uptime)" | tee "$OUT/uptime.txt"
: >"$OUT/marker"
(cd "$TREE/daemon" && "$CG" test --config "profile.dev.package.nabedra-container-apps.codegen-units=$units" \
  --locked --features integration-faults --test vlink006 --no-run) >"$OUT/build.log" 2>&1
rc=$?
BIN=$(sed -n 's/.*Executable tests\/vlink006.rs (\(.*\))$/\1/p' "$OUT/build.log" | tail -1)
if [ "$rc" -ne 0 ] || [ -z "$BIN" ] || grep -q '^error' "$OUT/build.log"; then
  grep -E '^(error|warning: unused)' -A12 "$OUT/build.log" | head -60
  echo "build failed ($rc)"
  exit 2
fi
case $BIN in /*) ;; *) BIN=$TREE/daemon/$BIN ;; esac
sha256sum "$BIN" | cut -d' ' -f1 >"$OUT/harness.sha256"
# Proof of which tree the linked library was compiled from: a library written by this build that
# holds paths of this tree and none of the other one.
lib=$(find "$CARGO_TARGET_DIR/debug/deps" -name 'libnabedra_container_apps-*.rlib' -newer "$OUT/marker")
other=tree-control
[ -z "$PATCH" ] || other=tree
own_n=$(grep -a -o "/\.run/$name/" $lib /dev/null | wc -l)
other_n=$(grep -a -o "/\.run/$other/" $lib /dev/null | wc -l)
echo "library ${lib##*/}: paths of .run/$name $own_n, of .run/$other $other_n" | tee "$OUT/library.txt"
rm "$OUT/marker"
[ "$own_n" -gt 0 ] && [ "$other_n" -eq 0 ] || { echo "the linked library is not this tree's"; exit 2; }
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
