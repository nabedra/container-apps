#!/usr/bin/env bash
# The three controllers of 1.2.2's up.sh (m1, m2 ingress, m3), made with `nca setup` and `nca join`.
# Usage: up.sh LOG_FILE [clean]; NCA_BIN is the build under test.
set -u
ROOT=$(git rev-parse --show-toplevel)
OUTLOG=$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")
# shellcheck disable=SC1091
source "$ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3)
if [ "${2:-}" = clean ]; then
    clean
    exit 0
fi
three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}
echo "binary sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $(uptime)" >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
umask 077
# 755, not 700 as before: 1.2.6 runs the ingress as its own user, which has to execute the binary.
install -m 755 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
done
# The setup output holds the admin key: it goes only to the key file.
MX_TIMEOUT=240 nca_on m1 setup --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "setup gave no key" >>"$OUTLOG"; exit 2; }
MX_TIMEOUT=240 join_machine m2 m1 controller --ingress || exit 2
MX_TIMEOUT=240 join_machine m3 m1 controller || exit 2
wait_until 180 "three active machines, three voters" three_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "three machines active, three voters; $(uptime)" >>"$OUTLOG"
