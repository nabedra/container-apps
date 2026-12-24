#!/usr/bin/env bash
# Sets autoscale_interval in the node config of the machines of the COR-302 cluster and restarts their daemons.
# Usage: setcfg.sh CONTROLLER_SECONDS WORKER_SECONDS   (m1, m2, m4 get the first, m3 the second; fractions allowed)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor302}
cfg() {  # machine seconds
    local tmp
    tmp=$(mktemp)
    docker exec "$LIVE_PREFIX-$1" cat /etc/nca/config.json >"$tmp"
    python3 -c '
import json, sys
c = json.load(open(sys.argv[2]))
s = float(sys.argv[1])
c["autoscale_interval"] = {"secs": int(s), "nanos": int(round((s - int(s)) * 1e9))}
print(json.dumps(c))
' "$2" "$tmp" >"$tmp.new" || { echo "cfg $1 failed" >&2; rm -f "$tmp" "$tmp.new"; return 1; }
    docker exec -i "$LIVE_PREFIX-$1" sh -ec 'cat > /etc/nca/config.json && systemctl restart nca' <"$tmp.new"
    rm -f "$tmp" "$tmp.new"
}
for m in m1 m2 m4; do cfg $m "$1" || exit 1; done
cfg m3 "$2" || exit 1
for m in m1 m2 m3 m4; do
    for _ in $(seq 40); do docker exec "$LIVE_PREFIX-$m" test -S /run/nca/nca.sock && break; sleep 1; done
done
sleep 8
for m in m1 m2 m3 m4; do echo "$m $(docker exec "$LIVE_PREFIX-$m" sh -c "systemctl is-active nca; grep -o '\"autoscale_interval\": {[^}]*}' /etc/nca/config.json" | tr '\n' ' ')"; done
