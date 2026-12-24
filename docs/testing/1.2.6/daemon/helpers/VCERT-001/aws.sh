#!/usr/bin/env bash
# VCERT-001 on a test machine: its fixed tests and its live part (scripts/live/vcert_more.py), on three Docker machines.
# minutes: 70
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
sudo apt-get install -y -q python3-cryptography >/dev/null
# VCERT-005 (backup and restore) is not this record: its last part is skipped.
VCERT_MORE_D_UNTIL=0 timeout 1800 python3 scripts/live/vcert_more.py "$NCA_BIN" "$RECORD_OUT/live" >"$RECORD_OUT/live.log" 2>&1
rows "$RECORD_OUT/live/results.json" VCERT-001
verdict "VCERT-001 live observations" "$?" "scripts/live/vcert_more.py"
fixed_tests accepts_every_format rejects_bad_input
finish
