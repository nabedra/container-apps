#!/usr/bin/env bash
# VUPD-002 on 1.2.6: the 1.2.4 check of the record, from release/1.2.5 (5deee38c) to 1.2.6 and
# from 1.2.6 to a build that calls itself 1.2.7 (shared-older/vupd.sh and vupd.py).
# minutes: 200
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
. docs/testing/1.2.6/daemon/helpers/shared-older/vupd.sh
legs VUPD-002 a60 b60 c60 noperiodic
