#!/bin/bash
# From the candidate checkout. Output goes outside the clone on Linux.
set -euo pipefail
out=$(realpath -m "$1")
old=${2:-821c59b81575a77556e80e4e124327ac13020bb3}
new=$(git rev-parse "${3:-HEAD}^{commit}")
umask 077
mkdir -p "$out"
if [[ ${REUSE_BASE:-0} == 1 ]]; then
    [[ ! -e "$out/live" && -x "$out/1.2.12/nca-linux-amd64" ]]
    cmp -s "$out/local.pem" "$out/src-1.2.12/daemon/release-keys/release-2026-12.pub.pem"
    openssl pkey -in "$out/local.key" -pubout | cmp -s - "$out/local.pem"
    cmp -s "$out/src-1.2.12/sdk/python/pyproject.toml" <(git show "$old:sdk/python/pyproject.toml")
    versions=(1.3.0 1.3.1)
else
    [[ ! -e "$out/local.key" ]]
    openssl genpkey -algorithm ed25519 -out "$out/local.key"
    openssl pkey -in "$out/local.key" -pubout -out "$out/local.pem"
    versions=(1.2.12 1.3.0 1.3.1)
fi
export CARGO_TARGET_DIR="$out/target" CARGO_BUILD_JOBS=3 CARGO_INCREMENTAL=0
export CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
for version in "${versions[@]}"; do
    ref=$new
    [[ $version != 1.2.12 ]] || ref=$old
    s="$out/src-$version"
    if [[ $version != 1.2.12 ]]; then s=$(mktemp -d "$s.XXXXXXXX"); fi
    echo "$version $(git rev-parse "$ref")"
    mkdir -p "$s" "$out/$version"
    git archive "$ref" daemon sdk/python .cargo rust-toolchain.toml LICENSE README.md | tar -C "$s" -xf -
    cp "$out/local.pem" "$s/daemon/release-keys/release-2026-12.pub.pem"
    sed -i '/pub const CHECK_INTERVAL:/s/24 \* 60 \* 60/60/' "$s/daemon/src/update/cluster.rs"
    grep 'pub const CHECK_INTERVAL: Duration = Duration::from_secs(60);' "$s/daemon/src/update/cluster.rs"
    if [[ $version == 1.3.1 ]]; then
        sed -i '/^name = "nabedra-container-apps"$/ {n;s/"1.3.0"/"1.3.1"/;}' "$s/daemon"/Cargo.{lock,toml}
    fi
    (cd "$s/daemon" && nice -n 10 cargo build --offline --locked --release --bin nca)
    install -m755 "$CARGO_TARGET_DIR/release/nca" "$out/$version/nca-linux-amd64"
    (cd "$out" && "$version/nca-linux-amd64" version && sha256sum "$version/nca-linux-amd64")
done
