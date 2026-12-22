#!/usr/bin/env bash
# The two builds of VUPD-005, in ~/nca127/rel/t-u5: A-faults (release A with the pause points)
# and A-inplace (release A that writes the download straight to the installed path, the control).
#
#   build.sh faults|inplace
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
S=$ROOT/docs/testing/1.2.4/daemon/helpers/shared
OUT=$HOME/nca127/rel/t-u5
export FIX_REF=12af2d56
mkdir -p "$OUT"
case ${1:?faults|inplace} in
faults) bash "$S/releases.sh" build "$OUT/A-faults" A faults ;;
inplace) bash "$S/releases.sh" build "$OUT/A-inplace" A "$HERE/inplace.patch" ;;
*) exit 2 ;;
esac
