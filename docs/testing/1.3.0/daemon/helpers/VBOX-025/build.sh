#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
export CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0
# Enable the controlled IMDS and S3 endpoints in the daemon dependency.
sed -e 's/vbox024/vbox025/g' -e "s|^here=.*|here=$here|" \
    -e '/^\[dependencies\]/i[features]\ndefault = ["daemon"]\ndaemon = []' \
    -e '/^nabedra-container-apps = /s/ }$/, features = ["integration-faults"] }/' \
    "$here/../VBOX-024/build.sh" >"$out/build.sh"
bash "$out/build.sh" "$out"
