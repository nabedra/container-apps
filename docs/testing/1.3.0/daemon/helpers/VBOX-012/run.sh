#!/bin/bash
# Reuse the two-machine fixture with this record's Python entry point.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
launcher=$(mktemp -d "$1/launcher.XXXXXXXX")
mkdir "$launcher/cluster"
ln -s "$here/../VBOX-024" "$launcher/VBOX-024"
ln -s "$here/check.py" "$launcher/cluster/check.py"
ln -s "$here/../VBOX-005/run.sh" "$launcher/cluster/run.sh"
bash "$launcher/cluster/run.sh" "$@"
