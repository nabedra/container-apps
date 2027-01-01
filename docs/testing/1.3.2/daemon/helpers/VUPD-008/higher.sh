#!/bin/bash
# bash higher.sh OUT: a second program from the same source with the next version, for example 1.3.3 beside 1.3.2.
# It builds in the checkout, as the release does, and puts the two files of the version back.
set -euo pipefail
out=$(realpath -m "$1")
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)/daemon"
old=$(sed -n 's/^version = "\(.*\)"/\1/p' Cargo.toml | head -1)
new=${old%.*}.$((${old##*.} + 1))
keep=$(mktemp -d)
cp Cargo.toml Cargo.lock "$keep"
[[ ! -e target/release/nca ]] || cp -p target/release/nca "$keep"
back() { cp "$keep"/Cargo.* . && { [[ ! -e $keep/nca ]] || cp -p "$keep/nca" target/release/nca; }; }
trap back EXIT
sed -i '/^name = "nabedra-container-apps"$/ {n;s/"'"$old"'"/"'"$new"'"/;}' Cargo.toml Cargo.lock
git diff --stat -- Cargo.toml Cargo.lock
start=$SECONDS
cargo build --release --locked 2>&1 | tail -n 2
install -m 755 target/release/nca "$out"
echo "built $("$out" version) in $((SECONDS - start)) s, $(sha256sum <"$out" | cut -d' ' -f1)"
