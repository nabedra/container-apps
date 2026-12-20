#!/usr/bin/env bash
# REC-009: put another `nca` binary on the 5 machines of the cluster (the negative control's mutant), one machine at a time:
# copy, move into place, restart the daemon, wait until all 5 machines are active with a quorum before the next.
# Usage: swap-binary.sh BINARY      env: LIVE_PREFIX LIVE_SUBNET_PREFIX (defaults of this record)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BIN=$(realpath "${1:?usage: swap-binary.sh BINARY}")
for m in m3 m5 m4 m2 m1; do
    c=$LIVE_PREFIX-$m
    docker cp "$BIN" "$c:/usr/local/bin/nca.next" && docker exec "$c" sh -ec 'chmod 700 /usr/local/bin/nca.next && mv -f /usr/local/bin/nca.next /usr/local/bin/nca && systemctl restart nca' || exit 2
    for _ in $(seq 40); do docker exec "$c" test -S /run/nca/nca.sock && break; sleep 1; done
    PYTHONPATH=$HERE/../shared python3 - <<'PY' || exit 2
import restore_lib as R
key = R.read_key("main")
def ok():
    for ctl in ("m1", "m2", "m4"):
        try:
            api = R.Api(R.ip(ctl), key)
            ms = api.items("/v3/machines")
            st = api.get("/v3/cluster/status")
            return len(ms) == 5 and all(m["state"] in ("active", "draining") for m in ms) and st["quorum_available"] and st["leader_id"]
        except Exception:
            continue
    return False
if not R.wait_until("cluster healthy", ok, 90, 2):
    raise SystemExit("cluster not healthy after the swap")
PY
    echo "$m $(docker exec "$c" sha256sum /usr/local/bin/nca | cut -c1-16)"
done
