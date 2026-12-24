#!/usr/bin/env bash
# VLINK-006, the check after its fix round. Usage: run.sh OUT [PATCH]
# Builds vlink006.rs (the harness, see EXPECTED.md) in a scratch copy of the product at REF, plus
# PATCH for the control, and runs the seeds side by side, one process each. No file of the checkout
# changes and no repository test is added. For a GitHub-hosted runner:
#
#   gh workflow run record.yml --ref check/VLINK-006-second -f record=VLINK-006 \
#     -f ref=check/VLINK-006-second \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-006/second/run.sh "$RECORD_OUT"'
#
# The control: the same with `"$RECORD_OUT" docs/testing/1.2.5/daemon/helpers/VLINK-006/second/control.patch`.
# Exits 1 when a seed failed (expected for the control).
#   SEEDS="1 2"   default 1..10        REF=<commit>   default 3b5e15ad (release/1.2.5)
#   BUILD_ONLY=1  build the harness and stop
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
SHARED=$(cd "$HERE/../../shared" && pwd)
OUT=$(realpath -m "${1:?out dir}")
PATCH=${2:+$(realpath "$2")}
REF=${REF:-3b5e15ada0f87cafcbd99911d75ec3fcf58ade64}
SEEDS=${SEEDS:-$(seq 1 10)}
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-${RUNNER_TEMP:?}/vlink006-target}
# The control leaves out the tries beside the pass criteria: each is made once.
BESIDE=1
[ -z "$PATCH" ] || BESIDE=0

name=tree${PATCH:+-control}
TREE=$ROOT/.run/$name
rm -rf "$TREE"
mkdir -p "$TREE" "$OUT"

# The checkout of the runner is shallow: fetch the product, and show that the checkout differs from
# it in docs/ only.
git -C "$ROOT" cat-file -e "$REF^{commit}" 2>/dev/null || git -C "$ROOT" fetch -q --depth=1 origin "$REF" || exit 2
git -C "$ROOT" rev-parse "$REF" >"$OUT/commit.txt"
git -C "$ROOT" rev-parse HEAD >"$OUT/checkout.txt"
git -C "$ROOT" diff --name-only "$REF" HEAD >"$OUT/checkout-differs.txt"
if grep -qv '^docs/' "$OUT/checkout-differs.txt"; then
  echo "the checkout differs from the product outside docs/"
  exit 2
fi
echo "CHECK product $(cat "$OUT/commit.txt"), checkout $(cat "$OUT/checkout.txt"), differing files outside docs/: 0"
# The release binary the workflow built from the checkout (not what the harness runs).
release=$ROOT/daemon/target/release/nca
if [ -x "$release" ]; then
  { sha256sum "$release" | cut -d' ' -f1; "$release" --version; } >"$OUT/release.txt"
  echo "CHECK release binary of the workflow: $(tr '\n' ' ' <"$OUT/release.txt")"
fi
{
  uname -r -m
  nproc
  grep -E '^MemTotal' /proc/meminfo
  rustc --version
} >"$OUT/runner.txt" 2>&1

git -C "$ROOT" archive "$REF" | tar -x -C "$TREE" || exit 2
if [ -n "$PATCH" ]; then
  patch -p1 -d "$TREE" <"$PATCH" >"$OUT/patch.log" 2>&1 || { cat "$OUT/patch.log"; exit 2; }
  sha256sum "$PATCH" | cut -d' ' -f1 >"$OUT/patch.sha256"
fi
cp "$HERE/vlink006.rs" "$TREE/daemon/tests/vlink006.rs"
sha256sum "$HERE/vlink006.rs" "$HERE/site06.py" "$SHARED/website.py" | sed "s|$ROOT/||" >"$OUT/sources.sha256"
# A target directory shared by two trees links the other tree's library, as cargo compares only
# times (the first check met this): newer times and file names of its own for each tree.
find "$TREE" -type f -exec touch {} +
units=240
[ -z "$PATCH" ] || units=241

echo "build start: $(date -u +%FT%TZ) $(uptime)" | tee "$OUT/uptime.txt"
: >"$OUT/marker"
(cd "$TREE/daemon" && cargo test --config "profile.dev.package.nabedra-container-apps.codegen-units=$units" \
  --locked --features integration-faults --test vlink006 --no-run) >"$OUT/build.log" 2>&1
rc=$?
BIN=$(sed -n 's/.*Executable tests\/vlink006.rs (\(.*\))$/\1/p' "$OUT/build.log" | tail -1)
if [ "$rc" -ne 0 ] || [ -z "$BIN" ] || grep -q '^error' "$OUT/build.log"; then
  grep -E '^(error|warning)' -A12 "$OUT/build.log" | head -80
  echo "build failed ($rc)"
  exit 2
fi
case $BIN in /*) ;; *) BIN=$TREE/daemon/$BIN ;; esac
sha256sum "$BIN" | cut -d' ' -f1 >"$OUT/harness.sha256"
# Proof of which tree the linked library was compiled from.
lib=$(find "$CARGO_TARGET_DIR/debug/deps" -name 'libnabedra_container_apps-*.rlib' -newer "$OUT/marker")
other=tree-control
[ -z "$PATCH" ] || other=tree
own_n=$(grep -a -o "/\.run/$name/" $lib /dev/null | wc -l)
other_n=$(grep -a -o "/\.run/$other/" $lib /dev/null | wc -l)
echo "library ${lib##*/}: paths of .run/$name $own_n, of .run/$other $other_n" | tee "$OUT/library.txt"
rm "$OUT/marker"
[ "$own_n" -gt 0 ] && [ "$other_n" -eq 0 ] || { echo "the linked library is not this tree's"; exit 2; }
echo "build end: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/uptime.txt"
echo "CHECK harness binary sha256 $(cat "$OUT/harness.sha256")"
[ -z "${BUILD_ONLY:-}" ] || exit 0

# The codes, keys and test CA of the run never leave the machine.
cleanup() {
  pkill -f "site06.py $OUT/seed-" 2>/dev/null
  rm -rf "$OUT"/seed-*/secret-web "$OUT"/seed-*/secret-pki
}
trap cleanup EXIT
echo "run start: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/uptime.txt"
declare -A pid
for s in $SEEDS; do
  rm -rf "$OUT/seed-$s"
  mkdir -p "$OUT/seed-$s"
  SEED=$s OUT=$OUT SHARED=$SHARED HERE=$HERE BESIDE=$BESIDE VLINK006_CA=$OUT/seed-$s/secret-pki/ca.crt \
    timeout -k 30 1500 "$BIN" --exact vlink006_seed --nocapture >"$OUT/seed-$s/run.log" 2>&1 &
  pid[$s]=$!
done
: >"$OUT/exit.txt"
failed=0
for s in $SEEDS; do
  wait "${pid[$s]}"
  rc=$?
  [ "$rc" -eq 0 ] || failed=1
  echo "seed $s exit $rc" | tee -a "$OUT/exit.txt"
done
echo "run end: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/uptime.txt"
for s in $SEEDS; do
  if [ "$s" = 1 ]; then
    grep -a ' OBS \| TEXT \| beside (c)\|panicked' "$OUT/seed-$s/run.log" | cut -c1-700
  else
    grep -a ' OBS .* FALSE \| TEXT \|panicked' "$OUT/seed-$s/run.log" | cut -c1-700
  fi
  grep -a ' end: ' "$OUT/seed-$s/run.log" | cut -c1-200
  gzip -9 "$OUT/seed-$s/run.log"
  [ ! -f "$OUT/seed-$s/calls.jsonl" ] || gzip -9 "$OUT/seed-$s/calls.jsonl"
done
gzip -9 "$OUT/build.log"
du -sh "$OUT"
exit "$failed"
