#!/usr/bin/env bash
# A TRIAL, not a record: parts of VUPD-003, leg from125. Nothing here is counted; removed after the run.
# minutes: 45
# timed: yes
# judged: no
# build: a 5deee38c
# build: control 0915bef12
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: control_next docs/testing/1.2.4/daemon/helpers/VUPD-003/final/control-no-signature.patch
export TRIAL=docs/testing/1.2.6/daemon/helpers/OLDB-31 ONE_LEG=from125
. "$TRIAL/vupd.sh"
legs VUPD-003 control
