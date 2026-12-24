#!/usr/bin/env bash
# VAWS-004 final verification: criterion 7 only, from 1.2.5 to r1.
# minutes: 45
# build: old 5deee38c
# build: r1 docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-a.patch
set -euo pipefail
here=docs/testing/1.2.6-aws/daemon/helpers/VAWS-004
. "$here/releases.sh"
vaws_release old "$NCA_BIN_old" 1.2.5
vaws_release r1 "$NCA_BIN_r1" 1.2.6 1.2.5
holds "$VAWS_REL/r1" a
python3 -B "$here/run.py" "$RECORD_OUT" mixed
