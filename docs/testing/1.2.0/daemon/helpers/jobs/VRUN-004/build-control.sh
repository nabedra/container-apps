#!/usr/bin/env bash
# Build one control variant of the daemon for VRUN-004 in a scratch copy outside the repository.
#   build-control.sh STAGE observer-coverage|attempt-scope
# The mutated source never enters the repository: only the two patch files next to this script do.
# Debug profile, one build at a time, in the warm target directory of the 1.2.0 build.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
stage=$1
variant=$2
case $variant in
    observer-coverage) patch_file=$here/mutant-observer-coverage.patch ;;
    attempt-scope) patch_file=$here/mutant-attempt-scope.patch ;;
    *) echo "unknown variant $variant" >&2; exit 2 ;;
esac

rm -rf "$stage/source"
mkdir -p "$stage/source/daemon"
cp "$root/README.md" "$stage/source/"
cp "$root/daemon/Cargo.toml" "$root/daemon/Cargo.lock" "$stage/source/daemon/"
cp -r "$root/daemon/src" "$stage/source/daemon/"
(cd "$stage/source" && patch -p1 --forward <"$patch_file")

git -C "$root" rev-parse HEAD
CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$HOME/.cache/nca120-cargo} \
    nice -n 10 cargo build --locked --jobs 4 --bin nca --manifest-path "$stage/source/daemon/Cargo.toml"
install -m 755 "${CARGO_TARGET_DIR:-$HOME/.cache/nca120-cargo}/debug/nca" "$stage/nca-$variant"
sha256sum "$stage/nca-$variant"
