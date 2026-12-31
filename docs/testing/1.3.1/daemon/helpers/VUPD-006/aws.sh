#!/usr/bin/env bash
# minutes: 100
# timed: yes
# ubuntu: 24.04
# build: control docs/testing/1.3.1/daemon/helpers/VUPD-006/control.patch
#
# VUPD-006: the check, then its negative control on a cluster of its own. Both wait for the daily check of 1.2.12.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
export PATH=$PATH:/usr/sbin
build=$HOME/vupd006
mkdir -p "$RECORD_OUT"
bash "$here/build.sh" "$build" "$NCA_BIN" "${NCA_BIN_control:?no control build}" 2>&1 | tee "$RECORD_OUT/build.txt"
check=0 control=0
bash "$here/run.sh" "$build" count "$RECORD_OUT/check" 2>&1 | tee "$RECORD_OUT/check.txt" || check=1
bash "$here/run.sh" "$build" control "$RECORD_OUT/control" 2>&1 | tee "$RECORD_OUT/control.txt" || control=1
echo "check: $check, control: $control (0: as it has to be)"
[ "$check" = 0 ] && [ "$control" = 0 ]
