#!/usr/bin/env bash
# A TRIAL, not a record: parts of VUPD-004, leg from125. Nothing here is counted; removed after the run.
# minutes: 90
# timed: yes
# judged: no
# build: a 5deee38c
# build: noguard 00d8da08b
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: noguard_next docs/testing/1.2.4/daemon/helpers/VUPD-004/noguard.patch
export TRIAL=docs/testing/1.2.6/daemon/helpers/OLDB-41 ONE_LEG=from125
. "$TRIAL/vupd.sh"
legs VUPD-004 noguard
