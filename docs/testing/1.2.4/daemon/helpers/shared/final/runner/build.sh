#!/usr/bin/env bash
# On a GitHub runner (record.yml), from the checkout of F (release/1.2.5 at 982a4fc9), after the
# workflow's unpatched release build: builds each VARIANT (final/patches/VARIANT.patch on top of the
# checkout) with the shipping profile. OUT gets the binaries; SHA256SUMS.txt names them.
#
#   build.sh OUT VARIANT...
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mkdir -p "$1"
OUT=$(realpath "$1")
shift
cd "$(git -C "$HERE" rev-parse --show-toplevel)"
git diff --quiet -- daemon
echo "checkout $(git rev-parse HEAD)"
echo "unpatched $(sha256sum daemon/target/release/nca | cut -d' ' -f1)"
for v in "$@"; do
    git apply "$HERE/../patches/$v.patch"
    git diff --stat
    start=$(date +%s)
    (cd daemon && cargo build --release --locked 2>&1 | tail -n 3)
    install -m 755 daemon/target/release/nca "$OUT/$v"
    git checkout -q -- daemon
    echo "$v built in $(($(date +%s) - start)) s: $(sha256sum "$OUT/$v" | cut -d' ' -f1) $(stat -c %s "$OUT/$v") bytes, $("$OUT/$v" version)"
done
(cd "$OUT" && sha256sum "$@") >"$OUT/SHA256SUMS.txt"
