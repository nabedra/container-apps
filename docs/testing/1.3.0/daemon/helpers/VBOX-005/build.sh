#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
# Share the VBOX-013 Cargo manifest, including both daemon feature flags.
sed -e 's/vbox013/vbox005/g' -e "s|^here=.*|here=$here|" \
    "$here/../VBOX-013/build.sh" >"$out/driver-build.sh"
bash "$out/driver-build.sh" "$out"
