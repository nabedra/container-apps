#!/bin/bash
# bash build.sh OUT : the VBOX-013 driver, whose API certificate also names $API_NAME.
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
root=$(git -C "$here" rev-parse --show-toplevel)
mkdir -p "$out"
sed -e "s|\"\(\.\./\)*daemon/tests|\"$root/daemon/tests|" \
    -e "s|^mod network;|#[path = \"$here/../VBOX-013/network.rs\"]\nmod network;|" \
    -e 's|admin_sans: vec!\[\]|admin_sans: std::env::var("API_NAME").into_iter().collect()|' \
    "$here/../VBOX-013/driver.rs" >"$out/driver.rs"
grep -q API_NAME "$out/driver.rs"
sed -e "s|here=\\$here/|here=$out/|" -e 's/vbox024/vbox013/g' \
    -e "s|^here=.*|here=$out|" \
    -e '/^\[dependencies\]/i[features]\ndefault = ["daemon"]\ndaemon = []' \
    "$here/../VBOX-024/build.sh" >"$out/build.sh"
cd "$root"
bash "$out/build.sh" "$out"
