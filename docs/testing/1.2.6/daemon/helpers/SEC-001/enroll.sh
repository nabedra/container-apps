#!/usr/bin/env bash
# In place of the steps `install` and `enroll` of 1.2.2's run.sh (`nca install` and `nca init` are gone):
# m1 `nca setup` (controller, the ingress machine), m2 joins as a controller, m3 as a worker.
# Usage: enroll.sh RUN_DIR
set -u
ROOT=$(git rev-parse --show-toplevel)
# shellcheck disable=SC1091
source "$ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3)
active3() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))'
}
umask 077
# 755, not 700 as before: 1.2.6 runs the ingress as its own user, which has to execute the binary.
install -m 755 "$NCA_BIN" "$WORK/nca"
sha256sum "$WORK/nca" >"$1/binary.sha256"
for m in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$m"):/usr/local/bin/nca"
done
MX_TIMEOUT=240 nca_on m1 setup --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || exit 3
MX_TIMEOUT=240 join_machine m2 m1 controller || exit 3
MX_TIMEOUT=240 join_machine m3 m2 worker || exit 3
wait_until 180 "three active machines" active3 || exit 3
sleep 20 # the proxy of the ingress machine comes up with its resolver
