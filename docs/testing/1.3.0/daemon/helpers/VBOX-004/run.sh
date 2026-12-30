#!/bin/bash
set -euo pipefail
# Use VBOX-014's public-registry adaptation of VBOX-013. The sparse
# volume must cover placement for six 8 GiB disks plus the base and RAM.
here=$(realpath "$(dirname "$0")")
build=$(realpath "$1")
sed -e "s|^here=.*|here=$here|" \
    -e 's/ "$here\/check.py" "$2"/ "$here\/check.py"/' \
    -e 's/python3 -I -B "$here\/private.py" sudo/sudo/' \
    -e 's/ --check "$3"/ --check/' \
    -e 's|"$here/run.sh"|"$0"|g' \
    -e 's/16G ready\/volume/72G ready\/volume/' \
    -e 's/curl -fs --retry 10 --retry-connrefused/curl -fsS --retry 10 --retry-all-errors/' \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    "$here/../VBOX-013/run.sh" >"$build/run-004.sh"
bash "$build/run-004.sh" "$@"
