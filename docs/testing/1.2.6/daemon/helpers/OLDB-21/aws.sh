#!/usr/bin/env bash
# A TRIAL, not a record: parts of VUPD-002, leg from125. Nothing here is counted; removed after the run.
# minutes: 115
# timed: yes
# judged: no
# build: a 5deee38c
# build: a60 ae97a0c38
# build: b60 docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: c60 docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: noperiodic 6da373798
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: a60_next docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: b60_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: c60_next docs/testing/1.2.6/daemon/helpers/shared-older/to-128.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
# build: noperiodic_next docs/testing/1.2.4/daemon/helpers/VUPD-002/noperiodic60.patch
export TRIAL=docs/testing/1.2.6/daemon/helpers/OLDB-21 ONE_LEG=from125
. "$TRIAL/vupd.sh"
legs VUPD-002 a60 b60 c60 noperiodic
