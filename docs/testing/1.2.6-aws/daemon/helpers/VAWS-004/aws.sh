#!/usr/bin/env bash
# VAWS-004: the helper updates with the cluster. Three controllers in containers, two registries of the test and
# signed test releases, all on this one machine; no EC2 worker. EXPECTED.md says what is observed.
# minutes: 90
# build: old 5deee38c
# build: r1 docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-a.patch
# build: r2 docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/version-127.patch docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-b.patch
# build: control docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/version-127.patch docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-b.patch docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/never-propose.patch
set -euo pipefail
here=docs/testing/1.2.6-aws/daemon/helpers/VAWS-004
. "$here/releases.sh"
vaws_release old "$NCA_BIN_old" 1.2.5
vaws_release r1 "$NCA_BIN_r1" 1.2.6 1.2.5
vaws_release r2 "$NCA_BIN_r2" 1.2.7 1.2.6
vaws_release control "$NCA_BIN_control" 1.2.7 1.2.6
holds "$VAWS_REL/r1" a
holds "$VAWS_REL/r2" b
holds "$VAWS_REL/control" b
# (8) asks about a build without an image: the product as GitHub builds it must be one.
! grep -qaE '/nca-aws@sha256:[0-9a-f]{64}' "$NCA_BIN" || { echo "the plain product holds an AWS image"; exit 1; }
python3 -B "$here/run.py" "$RECORD_OUT"
