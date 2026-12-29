#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
export CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0
# main.rs selects laptop.rs unless the *outer* package enables daemon too.
sed -e 's/vbox024/vbox001/g' -e "s|^here=.*|here=$here|" \
    -e '/^\[dependencies\]/i[features]\ndefault = ["daemon"]\ndaemon = []' \
    "$here/../VBOX-024/build.sh" >"$out/build.sh"
sed -i 's/cargo build --offline/cargo build --release --offline/' "$out/build.sh"
bash "$out/build.sh" "$out"
