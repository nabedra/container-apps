#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
export CARGO_INCREMENTAL=0
# Link the existing LinuxNet controller driver and the standalone guest fixture
# against the same unmodified host library.
sed -e 's/vbox024/vbox021/g' -e "s|^here=.*|here=$here|" \
    -e 's|\$here/driver.rs|$here/../VBOX-013/driver.rs|' \
    -e '/^\[dependencies\]/i[[bin]]\nname = "frames"\npath = "$here/frames.rs"\n[features]\ndefault = ["daemon"]\ndaemon = []' \
    -e 's/-j 2/-j 1/' "$here/../VBOX-024/build.sh" >"$out/build.sh"
bash "$out/build.sh" "$out"
