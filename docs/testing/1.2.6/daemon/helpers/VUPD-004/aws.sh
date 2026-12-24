#!/usr/bin/env bash
# VUPD-004 on 1.2.6: the 1.2.4 check of the record, from release/1.2.5 (5deee38c) to 1.2.6 and
# from 1.2.6 to a build that calls itself 1.2.7 (shared-older/vupd.sh and vupd.py).
# minutes: 150
# timed: yes
# judged: no
# build: a 5deee38c
# build: noguard 00d8da08b
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: noguard_next docs/testing/1.2.4/daemon/helpers/VUPD-004/noguard.patch
. docs/testing/1.2.6/daemon/helpers/shared-older/vupd.sh
legs VUPD-004 noguard
