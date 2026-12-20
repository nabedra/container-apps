#!/usr/bin/env bash
# SEC-303: one run on a fresh cluster, then the analysis.
#
#   LIVE_PREFIX=nca-bl-sec303 LIVE_SUBNET_PREFIX=172.31.248 LIVE_CLONE=<clone> \
#   [SEC303_BIN=prod|mut] [SEC303_PHASES=init,A,B1,R1,R2,RO,D1,D2] [SEC303_OUT=<dir>] [SEC303_PCAP=1] run.sh
#
# prod: the release binary of commit 468cc045 (nca-468cc045); mut: the control built from allow-all-imds.patch
# (`mutant helpers/SEC-303/allow-all-imds.patch rel/mut-SEC-303 468cc045`). The windows are 60 s (SEC303_WINDOW).
set -u
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
which=${SEC303_BIN:-prod}
if [ "$which" = mut ]; then export NCA_BIN=$HOME/nca123/rel/mut-SEC-303; else export NCA_BIN=$HOME/nca123/rel/nca-468cc045; fi
export SEC303_OUT=${SEC303_OUT:-$PWD/out-$which} SEC303_WINDOW=${SEC303_WINDOW:-60}
here=$(cd "$(dirname "$0")" && pwd)
echo "binary $NCA_BIN"; sha256sum "$NCA_BIN" | cut -c1-16; uptime
~/nca123/bin/live clean > /dev/null 2>&1
~/nca123/bin/live prepare && ~/nca123/bin/live enroll || exit 1
rm -rf "$SEC303_OUT"
python3 "$here/check.py" run > "$SEC303_OUT.log" 2>&1
echo "run rc=$?"
python3 "$here/analyze.py" "$SEC303_OUT" > "$SEC303_OUT/analyze.out" 2>&1
echo "analyze rc=$?"; uptime
echo "then: ~/nca123/bin/live clean; rm -f ~/nca123/rel/mut-SEC-303"
