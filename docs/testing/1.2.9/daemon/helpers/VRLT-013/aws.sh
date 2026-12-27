#!/usr/bin/env bash
# minutes: 45
# timed: yes
# machines: 8
# zones: 3
# private-peers: 3
# ubuntu: 24.04
# build: zoneproduct docs/testing/1.2.9/daemon/helpers/VRLT-013/builtin.patch
set -euo pipefail
umask 077
export PYTHONPATH="$PWD/sdk/python/src"
here=$(dirname "$0")
sha256sum "$NCA_BIN_zoneproduct" | cut -d' ' -f1 > "$RECORD_OUT/binary.sha256"
git rev-parse HEAD > "$RECORD_OUT/commit.txt"
python3 -u "$here/check.py"
