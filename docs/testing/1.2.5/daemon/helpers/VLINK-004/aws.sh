#!/usr/bin/env bash
# VLINK-004 on a test machine (scripts/aws/check): the four scenarios, then scenario 1 on the control.
# minutes: 75
# timed: yes
# judged: no
# build: control docs/testing/1.2.5/daemon/helpers/VLINK-004/control.patch
set -euo pipefail
mkdir -p .run
trap 'cp -r docs/testing/1.2.5/daemon/helpers/../evidence/cluster_link/assets/VLINK-004/final/. "$RECORD_OUT/" || true' EXIT
bash "$(dirname "$0")/final/run.sh" product "$NCA_BIN"
bash "$(dirname "$0")/final/run.sh" control "$NCA_BIN_control"
