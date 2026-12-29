#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
export CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0
sed -e 's/vbox024/vbox023/g' -e "s|^here=.*|here=$here|" "$here/../VBOX-024/build.sh" >"$out/build.sh"
bash "$out/build.sh" "$out"
