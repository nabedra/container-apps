#!/usr/bin/env bash
# minutes: 60
# timed: yes
# ubuntu: 24.04
# build: control docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-003/control.patch
#
# VROLL-005 on 1.3.1, second of two parts, and then its negative control: (b), (e) and (i), one deploy each.
set -euo pipefail
exec bash "$(dirname "$0")/../VROLL5A-1/part.sh" "l m o g h 6" control
