#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
export CARGO_BUILD_JOBS=1 CARGO_INCREMENTAL=0
# Link the existing one-machine LinuxNet driver with local metadata and S3 support.
sed -e 's/vbox024/vbox016/g' -e "s|^here=.*|here=$here/../VBOX-013|" \
    -e '/^\[dependencies\]/i[features]\ndefault = ["daemon"]\ndaemon = []' \
    -e '/^nabedra-container-apps = /s/ }$/, features = ["integration-faults"] }/' \
    -e 's/-j 2/-j 1/' "$here/../VBOX-024/build.sh" >"$out/build.sh"
bash "$out/build.sh" "$out"
