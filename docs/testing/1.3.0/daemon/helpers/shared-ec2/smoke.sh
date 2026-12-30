#!/bin/bash
# The two-machine fixture of VBOX-012 up to one command in one guest. It proves the test machine, not a record.
# bash smoke.sh BUILD_DIR WP0_FIXTURE STAGE PYTHON_IMAGE
set -euo pipefail
here=$(realpath "$(dirname "$0")")
launcher=$(mktemp -d)
mkdir "$launcher/cluster"
ln -s "$here/../VBOX-024" "$launcher/VBOX-024"
ln -s "$here/smoke.py" "$launcher/cluster/check.py"
ln -s "$here/../VBOX-005/run.sh" "$launcher/cluster/run.sh"
bash "$launcher/cluster/run.sh" "$@"
