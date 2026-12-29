#!/usr/bin/env bash
# Build the manual-update pair and the starting binary without controller serialization.
set -euo pipefail
umask 077
cd "$(git rev-parse --show-toplevel)"
out=$(realpath -m "$1")
ref=$(git rev-parse "${2:-a32fe3116}^{commit}")
mkdir "$out"
echo "$ref" >"$out/REF"
openssl genpkey -algorithm ed25519 -out "$out/local.key"
openssl pkey -in "$out/local.key" -pubout -out "$out/local.pem"
export CARGO_TARGET_DIR="$out/target" CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0
export CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
for build in A B control; do
    src="$out/src-$build"
    mkdir "$src"
    git archive "$ref" daemon sdk/python .cargo rust-toolchain.toml LICENSE README.md | tar -C "$src" -xf -
    cp "$out/local.pem" "$src/daemon/release-keys/release-2026-12.pub.pem"
    version=1.3.0
    case "$build" in
        B)
            version=1.3.1
            sed -i '/^name = "nabedra-container-apps"$/ {n;s/"1.3.0"/"1.3.1"/;}' "$src/daemon"/Cargo.{lock,toml}
            ;;
        control)
            patch -s -d "$src" -p1 <docs/testing/1.2.4/daemon/helpers/VUPD-001/final/control.patch
            ;;
    esac
    (cd "$src/daemon" && nice -n 15 cargo build --offline --locked --release --bin nca)
    install -m755 "$CARGO_TARGET_DIR/release/nca" "$out/$build"
    "$out/$build" version | grep -F "$version"
    if [[ $build != control ]]; then
        mkdir "$out/release-$build"
        ln "$out/$build" "$out/release-$build/nca-linux-amd64"
        python3 -I scripts/release/sign_release.py "$out/release-$build" --version "$version" \
            --key "$out/local.key" --trusted "$out/local.pem" --updates-from 1.3.0 >/dev/null
    fi
done
(cd "$out" && sha256sum A B control >SHA256SUMS)
