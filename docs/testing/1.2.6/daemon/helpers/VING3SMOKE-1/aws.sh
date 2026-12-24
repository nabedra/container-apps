#!/usr/bin/env bash
# The smoke run of VING-003 (../VING-003/aws.sh with SMOKE set). It records; it judges nothing.
# minutes: 70
# timed: yes
# judged: no
# build: old 5deee38c9d8b1dcaa351215aa1e5163ee8bb3224
# build: skip docs/testing/1.2.6/daemon/helpers/VING-003/skip-check.patch
SMOKE=1 exec bash "$(dirname "${BASH_SOURCE[0]}")/../VING-003/aws.sh"
