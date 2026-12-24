#!/usr/bin/env bash
# The one build of its own that VUPD-005 needs on F: A-inplace (release A of F, test key, that writes
# the download straight to the installed path; the control). A, B and A-faults are the shared ones
# of ~/nca127/rel/updF. The control's subject is what is left on disk, not a speed: FAST=1.
#
#   build.sh
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
S=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
OUT=$HOME/nca127/rel/f-u5
export FIX_REF=982a4fc9 FAST=1
mkdir -p "$OUT"
bash "$S/releases.sh" build "$OUT/A-inplace" A "$HERE/inplace.patch"
