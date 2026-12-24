#!/usr/bin/env bash
# A TRIAL, not a record: parts of VUPD-005, leg from125. Nothing here is counted; removed after the run.
# minutes: 90
# timed: yes
# judged: no
# build: a 5deee38c
# build: a_faults 98562bdca
# build: inplace 6bb89418c
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: a_faults_next docs/testing/1.2.4/daemon/helpers/shared/final/patches/A-faults.patch
# build: inplace_next docs/testing/1.2.4/daemon/helpers/VUPD-005/final/inplace.patch
export TRIAL=docs/testing/1.2.6/daemon/helpers/OLDB-51 ONE_LEG=from125
. "$TRIAL/vupd.sh"
legs VUPD-005 a_faults inplace
