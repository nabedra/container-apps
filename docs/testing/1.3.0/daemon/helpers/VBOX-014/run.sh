#!/bin/bash
set -euo pipefail
# Reuse the LinuxNet driver and signed default image from VBOX-013. The
# snapshot check only needs its public registry, without a second login.
here=$(realpath "$(dirname "$0")")
build=$(realpath "$1")
sed -e "s|^here=.*|here=$here|" \
    -e 's/ "$here\/check.py" "$2"/ "$here\/check.py"/' \
    -e 's/python3 -I -B "$here\/private.py" sudo/sudo/' \
    -e 's/ --check "$3"/ --check/' \
    -e 's|"$here/run.sh"|"$0"|g' \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    "$here/../VBOX-013/run.sh" >"$build/run-014.sh"
bash "$build/run-014.sh" "$@"
