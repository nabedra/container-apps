#!/usr/bin/env bash
# The smoke run of VING-002's check: a little of everything, on the product and on the control. It shows that the
# harness works and judges nothing; it is no attempt of the record.
# minutes: 35
# timed: yes
# judged: no
# build: old 5deee38c
# build: next docs/testing/1.2.6/daemon/helpers/VING-002/next-version.patch
export SMOKE=1 QUIET=30 ROUTES=2 ROLLOUTS=1 CERTS=1 RESTARTS=1 DOWN=10 REPLACEMENTS=2 KILLS=1 CONTROL_PHASES="1 5 6"
exec bash "$(dirname "$0")/../VING-002/aws.sh"
