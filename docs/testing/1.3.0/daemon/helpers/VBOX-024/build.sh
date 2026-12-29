#!/bin/bash
set -euo pipefail
root=$(git rev-parse --show-toplevel)
here=$(realpath "$(dirname "$0")")
# Build an external driver with a path dependency. Keep the product tree and lock unchanged.
out=$(realpath -m "$1")
mkdir -p "$out"
cp "$root/daemon/Cargo.lock" "$out/"
cat >"$out/Cargo.toml" <<EOF
[package]
name = "vbox024"
version = "0.1.0"
edition = "2024"
[[bin]]
name = "vbox024"
path = "$here/driver.rs"
[[bin]]
name = "nca"
path = "$root/daemon/src/main.rs"
[dependencies]
nabedra-container-apps = { path = "$root/daemon" }
tokio = { version = "1", features = ["macros","rt-multi-thread"] }
serde_json = "1"
async-trait = "0.1"
futures-util = {version = "0.3",default-features = false,features=["std"]}
tracing-subscriber = "0.3"
[profile.dev]
debug = 0
EOF
cargo build --offline --manifest-path "$out/Cargo.toml" -j 2
