#!/bin/bash
# Reuse the two-machine fixture with this record's Python entry point.
# ONLY=cli runs the nca box cp case alone.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
launcher=$(mktemp -d "$1/launcher.XXXXXXXX")
mkdir "$launcher/cluster"
ln -s "$here/../VBOX-024" "$launcher/VBOX-024"
if [[ ${ONLY:-} == cli ]]; then
    # The fixture starts check.py without arguments and sudo drops the environment.
    printf 'import runpy, sys\nsys.argv = [%s, "cli"]\nrunpy.run_path(sys.argv[0], run_name="__main__")\n' \
        "'$here/check.py'" >"$launcher/cluster/check.py"
else
    ln -s "$here/check.py" "$launcher/cluster/check.py"
fi
ln -s "$here/../VBOX-005/run.sh" "$launcher/cluster/run.sh"
bash "$launcher/cluster/run.sh" "$@"
