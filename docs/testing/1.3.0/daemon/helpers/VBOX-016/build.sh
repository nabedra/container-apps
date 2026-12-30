#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
root=$(git -C "$here" rev-parse --show-toplevel)
mkdir -p "$out"
export CARGO_BUILD_JOBS=1 CARGO_INCREMENTAL=0
# The one-machine LinuxNet driver of VBOX-013, with the daemon's log in a file.
sed -e "s|\"\(\.\./\)*daemon/tests|\"$root/daemon/tests|" \
    -e "s|^mod network;|#[path = \"$here/../VBOX-013/network.rs\"]\nmod network;\n#[path = \"$here/../VBOX-003/log.rs\"]\nmod log;|" \
    -e 's|^async fn main() {|&\n    log::start();|' "$here/../VBOX-013/driver.rs" >"$out/driver.rs"
grep -q 'log::start' "$out/driver.rs"
# With local metadata and S3 support.
sed -e 's/vbox024/vbox016/g' -e "s|^here=.*|here=$out|" \
    -e '/^\[dependencies\]/i[features]\ndefault = ["daemon"]\ndaemon = []' \
    -e '/^nabedra-container-apps = /s/ }$/, features = ["integration-faults"] }/' \
    -e 's/-j 2/-j 1/' "$here/../VBOX-024/build.sh" >"$out/build.sh"
cd "$root"
bash "$out/build.sh" "$out"
