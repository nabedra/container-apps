#!/usr/bin/env bash
# VUPD-005 on 1.2.6: the 1.2.4 check of the record, from release/1.2.5 (5deee38c) to 1.2.6 and
# from 1.2.6 to a build that calls itself 1.2.7 (shared-older/vupd.sh and vupd.py).
# minutes: 150
# timed: yes
# build: a 5deee38c
# build: a_faults 98562bdca
# build: inplace 6bb89418c
# build: b_next docs/testing/1.2.6/daemon/helpers/shared-older/to-127.patch
# build: a_faults_next docs/testing/1.2.4/daemon/helpers/shared/final/patches/A-faults.patch
# build: inplace_next docs/testing/1.2.4/daemon/helpers/VUPD-005/final/inplace.patch
. docs/testing/1.2.6/daemon/helpers/shared-older/vupd.sh
legs VUPD-005 a_faults inplace
