#!/usr/bin/env bash
# minutes: 60
# timed: yes
# ubuntu: 24.04
#
# VROLL-005 on 1.3.1, first of two parts: the cases with the most waiting. ../VROLL5B-1 has the others and the control.
set -euo pipefail
exec bash "$(dirname "$0")/part.sh" "a b c d e f i j k n 7 8"
