#!/usr/bin/env bash
# VFAST-002 on a test machine (scripts/aws/check): the product, then part (1) on 1.2.4.
# minutes: 60
# timed: yes
# judged: no
# build: v124 573ac3c523a27337ced78e3afb02e4b2fccc8b1b
set -euo pipefail
here=$(dirname "$0")
sudo apparmor_parser -R /etc/apparmor.d/wg # it keeps wg of 1.2.4 from reading its key
ln -sf "$NCA_BIN" ~/nca127/rel/nca-125-6b8e39dc
ln -sf "$NCA_BIN_v124" ~/nca127/rel/nca-124-573ac3c5
# run.sh names the laptop's builds by their hash; here they are the ones GitHub built for this run.
sed -E "/^full\)/s/want=[0-9a-f]{64}/want=$(sha256sum "$NCA_BIN" | cut -d' ' -f1)/
    /^control\)/s/want=[0-9a-f]{64}/want=$(sha256sum "$NCA_BIN_v124" | cut -d' ' -f1)/" "$here/run.sh" >"$here/run-aws.sh"
bash "$here/run-aws.sh" full "$RECORD_OUT/full"
bash "$here/run-aws.sh" control "$RECORD_OUT/control"
