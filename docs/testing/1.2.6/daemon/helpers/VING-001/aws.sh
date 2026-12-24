#!/usr/bin/env bash
# VING-001: three one-machine clusters as containers on one machine (1.2.5, the product, the control).
# minutes: 45
# build: control docs/testing/1.2.6/daemon/helpers/VING-001/control-1.2.5.patch
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
# While the product is 1.2.5 it is also the reference. Once it is 1.2.6, EXPECTED.md says which build line to add above.
sudo apt-get install -y -q python3-hpack >/dev/null
bash "$here/run.sh" "$RECORD_OUT" "$NCA_BIN" "${NCA_BIN_ref:-$NCA_BIN}" "$NCA_BIN_control"
