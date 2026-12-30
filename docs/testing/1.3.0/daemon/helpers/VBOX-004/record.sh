#!/bin/bash
# bash record.sh BUILD_DIR WP0_FIXTURE STAGE DESKTOP_IMAGE CONTROL_IMAGE [--copies N --forks N]
# The control on its own runtime and cluster, then the record. Both run, whatever the first one says.
set -uo pipefail
here=$(realpath "$(dirname "$0")")
code=0
if bash "$here/unseeded.sh" "$3" "$1" "$1/unseeded"; then
    bash "$here/run.sh" "$1" "$2" "$1/unseeded" "$5" control || code=1
else
    echo 'the control runtime could not be made'
    code=1
fi
bash "$here/run.sh" "$1" "$2" "$3" "$4" fork "${@:6}" || code=1
exit $code
