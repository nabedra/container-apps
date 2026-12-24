#!/usr/bin/env bash
# VCERT-002 on a test machine: its fixed tests and its live part (scripts/live/vcert.py), on three Docker machines.
# minutes: 70
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
sudo apt-get install -y -q python3-cryptography >/dev/null
timeout 1800 python3 scripts/live/vcert.py "$NCA_BIN" "$RECORD_OUT/live" >"$RECORD_OUT/live.log" 2>&1
rows "$RECORD_OUT/live/results.json" VCERT-002
verdict "VCERT-002 live observations" "$?" "scripts/live/vcert.py"
fixed_tests selection_and_render
finish
