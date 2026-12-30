#!/bin/bash
# Two signed-test candidates from one commit. Keep the product checkout pristine.
set -euo pipefail
umask 077
out=$(realpath -m "$1")
mkdir -p "$out"
[[ ! -e "$out/local.key" ]]
git rev-parse HEAD
openssl genpkey -algorithm ed25519 -out "$out/local.key"
openssl pkey -in "$out/local.key" -pubout -out "$out/local.pem"
export CARGO_TARGET_DIR="$out/target" CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0
export CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
for version in 1.3.0 1.3.1; do
    src="$out/src-$version"
    mkdir "$src" "$out/$version"
    git archive HEAD daemon sdk/python .cargo rust-toolchain.toml LICENSE README.md | tar -C "$src" -xf -
    cp "$out/local.pem" "$src/daemon/release-keys/release-2026-12.pub.pem"
    if [[ $version == 1.3.1 ]]; then
        sed -i '/^name = "nabedra-container-apps"$/ {n;s/"1.3.0"/"1.3.1"/;}' "$src/daemon"/Cargo.{lock,toml}
    fi
    (cd "$src/daemon" && nice -n 12 cargo build --offline --locked --release --bin nca)
    install -m755 "$CARGO_TARGET_DIR/release/nca" "$out/$version/nca-linux-amd64"
    (cd "$out" && "$version/nca-linux-amd64" version && sha256sum "$version/nca-linux-amd64")
done
