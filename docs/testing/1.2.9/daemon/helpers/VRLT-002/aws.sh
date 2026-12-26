#!/usr/bin/env bash
# minutes: 45
# machines: 8
# zones: 3
# ubuntu: 24.04
# build: zoneproduct docs/testing/1.2.9/daemon/helpers/VRLT-002/builtin.patch
set -euo pipefail
umask 077
root=$(pwd)
here=$(dirname "$0")
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$RECORD_OUT/plain-binary.sha256"
export NCA_BIN="$NCA_BIN_zoneproduct"
grep -qaF 'vrlt002-registry:5000/nca-aws@sha256:26542596c7ac75578db4308185f1e5c58703f6550465fef873d8b8428bb45d1e' "$NCA_BIN"
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$RECORD_OUT/binary.aws.sha256"
git rev-parse HEAD >"$RECORD_OUT/commit.txt"
PYTHONPATH="$root/sdk/python/src" python3 -u "$here/aws_check.py" "$RECORD_OUT"
