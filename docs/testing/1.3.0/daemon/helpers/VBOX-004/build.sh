#!/bin/bash
# bash build.sh BUILD_DIR. The driver of VBOX-013, and for the control a guest agent that does not reseed.
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
root=$(git -C "$here" rev-parse --show-toplevel)
bash "$here/../VBOX-013/build.sh" "$out"
# A copy outside the product tree. The one line that reseeds has to be there, so that this notices a change.
rm -rf "$out/guest-without-reseed"
cp -r "$root/guest" "$out/guest-without-reseed"
cd "$out/guest-without-reseed"
line='crate::lifecycle::reseed(&entropy)?;'
[[ $(grep -rcF "$line" src/configure.rs) == 1 ]]
sed -i "s/crate::lifecycle::reseed(&entropy)?;/let _ = \&entropy;/" src/configure.rs
if grep -rF 'lifecycle::reseed(' src; then exit 1; fi
rustup target add x86_64-unknown-linux-musl
cargo build --release --locked --target x86_64-unknown-linux-musl --target-dir "$out/target-guest"
sha256sum "$out/target-guest/x86_64-unknown-linux-musl/release/nca-guest"
