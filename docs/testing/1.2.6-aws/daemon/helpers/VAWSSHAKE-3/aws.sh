#!/usr/bin/env bash
# Not a record: a shake-out of the VAWS-004 fixture on a product that has no built-in images yet. The same builds,
# releases, clusters and update as VAWS-004, with the helper's image given by its reference. To be removed once
# VAWS-004 has run.
# minutes: 60
# judged: no
# build: old 5deee38c
# build: r1 docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-a.patch
# build: r2 docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/version-127.patch docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-b.patch
set -euo pipefail
here=docs/testing/1.2.6-aws/daemon/helpers/VAWS-004
. "$here/releases.sh"
vaws_release old "$NCA_BIN_old" 1.2.5
vaws_release r1 "$NCA_BIN_r1" 1.2.6 1.2.5
vaws_release r2 "$NCA_BIN_r2" 1.2.7 1.2.6
python3 -B "$here/run.py" "$RECORD_OUT" shake
