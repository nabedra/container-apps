#!/usr/bin/env bash
# Brings up the EDGE-301 cluster: four machines (controllers m1, m2 with ingress, m4; worker m3), then sets
# autoscale_interval = 4 s in the node config of every machine and restarts the daemons.
# Env: NCA_BIN (default: the binary rel/CURRENT names), LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t6} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.115} LIVE_CLONE=${LIVE_CLONE:-t6}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
uptime
sha256sum "$NCA_BIN" | cut -c1-64
~/nca123/bin/live prepare && ~/nca123/bin/live enroll || exit 1
if docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -q "wg could not configure"; then
    echo "runner without WireGuard"
    exit 97
fi
for m in m1 m2 m3 m4; do
    docker exec "$LIVE_PREFIX-$m" cat /etc/nca/config.json |
        python3 -c 'import json,sys; c=json.load(sys.stdin); c["autoscale_interval"]={"secs":4,"nanos":0}; print(json.dumps(c))' |
        docker exec -i "$LIVE_PREFIX-$m" sh -ec 'cat > /etc/nca/config.json.new && mv /etc/nca/config.json.new /etc/nca/config.json && systemctl restart nca' || exit 1
    for _ in $(seq 60); do docker exec "$LIVE_PREFIX-$m" test -S /run/nca/nca.sock && break; sleep 1; done
    sleep 5
done
sleep 10
for m in m1 m2 m3 m4; do echo "$m $(docker exec "$LIVE_PREFIX-$m" systemctl is-active nca) $(docker exec "$LIVE_PREFIX-$m" grep -o '"autoscale_interval": {[^}]*}' /etc/nca/config.json)"; done
~/nca123/bin/live cli m1 cluster status | head -c 900; echo
uptime
