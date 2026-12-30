#!/bin/bash
# Reuse the VBOX-023 registry, controller and teardown with a larger XFS volume.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
mkdir -p "$1/VBOX-015"
runner=$(realpath "$1/VBOX-015")
ln -s "$here/../VBOX-024" "$1/VBOX-024"
ln -s "$here/check.py" "$runner/check.py"
sed 's/truncate -s 16G/truncate -s 80G/' "$here/../VBOX-023/run.sh" >"$runner/run.sh"
grep -q 'truncate -s 80G ready/volume' "$runner/run.sh"
bash "$runner/run.sh" "$@"
