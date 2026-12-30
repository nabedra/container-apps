#!/usr/bin/env bash
# Replays the answers of the run on 1.2.12 against the rule of two commits: replay.sh [BEFORE] [AFTER]
# Takes trial.rs and rule.rs from git as they are and builds them with replay.rs in a directory of its own.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
before=${1:-v1.2.12} after=${2:-1c67938a9}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work"/src/{before,after}
from() { git -C "$root" show "$1:daemon/src/$2"; }
for file in trial rule; do
    from "$before" "ingress/$file.rs" >"$work/src/${file}_before.rs"
    from "$after" "ingress/$file.rs" >"$work/src/${file}_after.rs"
done
structs() { # their definitions, with what is written above them
    for name in "$@"; do
        awk -v s="$name" '/^#\[derive|^\/\/\//{b=b $0 "\n"; next} $0 ~ "^pub struct " s " "{printf "%s", b; p=1} {b=""} p{print} p&&/^}/{exit}' "$work/source"
    done
}
from "$after" ingress/protocol.rs >"$work/source"
{
    echo 'pub use crate::types::*; use super::{rule::Held, steps::Split}; use serde::{Deserialize, Serialize};'
    structs History TakenStep TakenTrial
} >"$work/src/protocol.rs"
from "$after" types.rs >"$work/source"
{
    echo 'use serde::{Deserialize, Serialize}; pub type LogIndex = u64;'
    structs TrialCount TrialWave
} >"$work/src/types.rs"
cp "$here/replay.rs" "$work/src/main.rs"
cat >"$work/Cargo.toml" <<'T'
[package]
name = "replay"
version = "0.0.0"
edition = "2024"
[dependencies]
hyper = "1"
serde = { version = "1", features = ["derive"] }
tokio = { version = "1", features = ["sync", "time", "rt", "macros"] }
tracing = "0.1"
[workspace]
T
(cd "$work" && cargo build --quiet --release ${OFFLINE:+--offline})
zcat "$here/replay-input.txt.gz" | "$work/target/release/replay" "$before" "$after"
