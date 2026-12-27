#!/usr/bin/env bash
# minutes: 65
# build: fixture docs/testing/1.2.9/daemon/helpers/VRLT-003/fixture.patch
# build: next docs/testing/1.2.9/daemon/helpers/VRLT-003/fixture.patch docs/testing/1.2.9/daemon/helpers/VRLT-003/next.patch
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
bash "$here/run.sh" "$NCA_BIN_fixture" "$NCA_BIN_next" "$RECORD_OUT" "$here/update_only.py"
