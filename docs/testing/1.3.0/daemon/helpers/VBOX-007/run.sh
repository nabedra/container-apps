#!/bin/bash
set -euo pipefail
# Use VBOX-005's DNS-enabled controller and real app containers. Leave
# its worker unstarted. Keep /run/netns shared with the host's systemd.
here=$(realpath "$(dirname "$0")")
build=$(realpath "$1")
# Allow a cold conversion of the signed image before any rubric operation.
sed 's/time.monotonic() + 180/time.monotonic() + 600/' \
    "$here/../VBOX-023/fixture.py" >"$build/fixture.py"
sed -e "s|^here=.*|here=$here|" \
    -e '/^here=/a export VBOX007_FIXTURE=$(dirname "$0")' \
    -e 's|"$here/run.sh"|"$0"|g' \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    -e 's/16G/32G/' \
    -e 's/--retry-connrefused/--retry-all-errors --retry-delay 2/' \
    "$here/../VBOX-005/run.sh" >"$build/run-007.sh"
bash "$build/run-007.sh" "$@"
