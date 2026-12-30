#!/usr/bin/env bash
# minutes: 25
# timed: yes
# ubuntu: 24.04
# build: control docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-003/control.patch
#
# A dry start of the two parts of VROLL-005: one deploy of (e) with short pauses, with the product and with the control. It is no
# attempt and judges nothing. Sentences read NOT OBSERVED here, because the record asks for more. So it always ends as failed.
set -euo pipefail
export TRY=1 DEPLOYS=1 STABLE=30 AFTER=10
exec bash "$(dirname "$0")/../VROLL5A-1/part.sh" "e" control
