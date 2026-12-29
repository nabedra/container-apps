#!/bin/bash
set -euo pipefail
out=$(realpath -m "$1")
here=$(realpath "$(dirname "$0")")
mkdir -p "$out"
# Share the VBOX-024 dependency list, debug profile and offline two-job build.
sed -e 's/vbox024/vbox017/g' -e "s|^here=.*|here=$here|" "$here/../VBOX-024/build.sh" >"$out/build.sh"
bash "$out/build.sh" "$out"
