#!/usr/bin/env bash
# minutes: 45
# judged: no
# A SMOKE run, not a record: nothing here is counted. It shows that the parts of the older records' checks come
# up on 1.2.6. Removed again after the run.

H=docs/testing/1.2.6/daemon/helpers
sed -e 's/^for s in "chk enrolled" .*; do$/for s in "chk enrolled" workload control; do/' \
    -e 's/fixture enrolled workload daemons machine removed/fixture enrolled workload/' $H/SEC-001/aws.sh >"$HOME/sec001-smoke.sh"
RECORD_OUT=$RECORD_OUT/sec001 bash -c 'mkdir -p "$RECORD_OUT"; bash "$HOME/sec001-smoke.sh"'
sed 's/^KEEP=1 timeout 1500 bash/STAGES=deploy,inventory,post KEEP=1 timeout 1500 bash/' $H/SEC-014/aws.sh >"$HOME/sec014-smoke.sh"
RECORD_OUT=$RECORD_OUT/sec014 bash -c 'mkdir -p "$RECORD_OUT"; bash "$HOME/sec014-smoke.sh"'
