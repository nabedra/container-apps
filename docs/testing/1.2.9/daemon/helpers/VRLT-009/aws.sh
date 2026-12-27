#!/usr/bin/env bash
# minutes: 75
# timed: yes
# machines: 7
# zones: 3
# ubuntu: 24.04
# build: zoneproduct docs/testing/1.2.9/daemon/helpers/VRLT-009/builtin.patch
set -euo pipefail
export PYTHONPATH="$PWD/sdk/python/src"
here=$(dirname "$0")
sha256sum "$NCA_BIN_zoneproduct" | cut -d' ' -f1 > "$RECORD_OUT/binary.sha256"
python3 -u "$here/check.py"
