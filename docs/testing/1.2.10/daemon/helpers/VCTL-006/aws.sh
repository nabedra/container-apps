#!/usr/bin/env bash
# minutes: 25
# machines: 6
# zones: 3
# ubuntu: 24.04
# build: zoned docs/testing/1.2.10/daemon/helpers/VCTL-006/builtin.patch
# Only the supported three-zone promotion follow-up. The two-zone declaration remains unsupported.
set -euo pipefail
umask 077
here=$(dirname "$0")
export APP_IMAGE=docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662
grep -qaF "$APP_IMAGE" "$NCA_BIN_zoned"
{
    git rev-parse HEAD
    sha256sum "$NCA_BIN" "$NCA_BIN_zoned" | cut -d' ' -f1
    echo "$APP_IMAGE"
} >"$RECORD_OUT/aws-environment.txt"
PYTHONPATH="$PWD/sdk/python/src" python3 -u "$here/aws_check.py"
