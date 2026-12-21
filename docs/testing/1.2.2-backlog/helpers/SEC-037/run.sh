#!/usr/bin/env bash
# SEC-037: certificates issued by nca pass strict X.509 verification.
# Enrols the fixture in two stages (the fixture's `live enroll` does it in one): m1 (init), m2
# (controller), m3 (worker); first reading of the three certificates; then m4 joins (controller)
# and it is read too. The cluster is cleaned afterwards unless KEEP=1.
# Usage: LIVE_PREFIX=nca-bl-sec037 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t6 \
#        [NCA_BIN=binary] [SKIP_PREPARE=1] bash run.sh OUT_DIR
# Exit 0 only when every check line passed (both stages).
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUT="$(realpath -m "${1:?usage: run.sh OUT_DIR}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
PY=${PY:-$HOME/.local/bin/python3.13}
ADMIN_SAN=api.sec037.test
mkdir -p "$OUT"
cd "$REPO"

# live.sh defines prepare/enroll/clean; sourced here for its helpers (nca_on, join_machine, ...).
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE   # scripts/live, set by live.sh

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))'
}

echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $(uptime)"
[ -n "${SKIP_PREPARE:-}" ] || ~/nca123/bin/live prepare >/dev/null || exit 2

umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" --admin-san "$ADMIN_SAN" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
join_machine m2 m1 controller --ingress
join_machine m3 m2 worker
wait_until 120 "three active machines" three_active
echo "== stage first: three machines (m1, m2 controllers, m3 worker)"
$PY "$SELF/check.py" --stage first --machines m1,m2,m3 --out "$OUT" --admin-san "$ADMIN_SAN"
first=$?

join_machine m4 m2 controller
wait_until 120 "four active machines" active
echo "== stage fourth: m4 after it joined"
$PY "$SELF/check.py" --stage fourth --machines m4 --out "$OUT" --admin-san "$ADMIN_SAN"
fourth=$?
echo "exit codes: first $first, fourth $fourth"
[ -n "${KEEP:-}" ] || ~/nca123/bin/live clean >/dev/null 2>&1
[ "$first" = 0 ] && [ "$fourth" = 0 ]
