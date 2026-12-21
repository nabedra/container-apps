#!/usr/bin/env bash
# RES-010: a cluster of ONE machine (m1) in the Docker fixture of `live`. Run after `live prepare`.
# Stops m2, m3 and m4 (they stay prepared but unused), installs nca on m1 and runs `nca init`.
# Uses the same functions and files as `live enroll`; the admin key goes to $LIVE_WORK/api_key and is never printed.
# Environment as for `live`: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, NCA_BIN.
set -euo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:?} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?} LIVE_CLONE=${LIVE_CLONE:?}
export NCA_BIN=${NCA_BIN:?} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
LIVE_SH=$HOME/nca123/$LIVE_CLONE/docs/testing/1.2.0/daemon/helpers/shared/live.sh
# shellcheck disable=SC1090
source "$LIVE_SH"          # defines prepare, enroll, nca_on, mx, wait_until, ... ; runs nothing when sourced
for m in m2 m3 m4; do docker stop "$(ctr "$m")" >/dev/null; done
test -x "$NCA_BIN"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
"$WORK/nca" --version
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
docker cp "$WORK/nca" "$(ctr m1):/usr/local/bin/nca"
mx m1 nca install >>"$LOG"
wait_until 60 "NCA socket on m1" mx m1 test -S /run/nca/nca.sock
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
nca_on m1 cluster status >"$WORK/initial-cluster.json"
python3 "$HERE/lj.py" len voter_ids <"$WORK/initial-cluster.json" | grep -qx 1
printf 'Enrolled %s: one machine, m1\n' "$LIVE_PREFIX"
