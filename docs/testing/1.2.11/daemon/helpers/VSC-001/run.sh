#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
cd "$here/../../../../../../daemon"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cargo build --offline --locked --lib
target=$(cargo metadata --offline --locked --no-deps --format-version 1 |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["target_directory"])')
lib="$target/debug/libnabedra_container_apps.rlib"
rustc --edition 2024 "$here/check.rs" -L "dependency=$target/debug/deps" \
    --extern "nabedra_container_apps=$lib" -o "$work/check"
git rev-parse HEAD
rustc --version
uname -sm
printf 'daemon library SHA256 '
sha256sum < "$lib"
cd "$work"
sha256sum check
./check
