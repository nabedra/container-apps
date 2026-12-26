#!/usr/bin/env bash
# minutes: 45
# machines: 7
# zones: 3
# private-peers: 6
# ubuntu: 24.04
# network: installer-manual
# judged: no
set -euo pipefail
umask 077
here=$(dirname "$0")
sha256sum "$NCA_BIN" | cut -d' ' -f1 >"$RECORD_OUT/binary.aws.sha256"
git rev-parse HEAD >"$RECORD_OUT/commit.txt"
PYTHONPATH="$PWD/sdk/python/src" python3 -u "$here/aws_check.py"
