#!/usr/bin/env bash
# VUPD-001 on 1.2.6: the 1.2.4 check of the record, from release/1.2.5 (5deee38c) to 1.2.6 and
# from 1.2.6 to a build that calls itself 1.2.7 (shared-older/vupd.sh and vupd.py).
# minutes: 90
# timed: yes
# judged: no
# build: a 5deee38c
# build: control 18f095c6a
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: control_next docs/testing/1.2.4/daemon/helpers/VUPD-001/final/control.patch
. docs/testing/1.2.6/daemon/helpers/shared-older/vupd.sh
legs VUPD-001 control
