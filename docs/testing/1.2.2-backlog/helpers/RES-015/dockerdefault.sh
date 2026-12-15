#!/usr/bin/env bash
# RES-015: show, or remove, the log options in the daemon.json of the inner Docker of each of the four machines of
# the cluster (only the machines of this cluster). Usage: dockerdefault.sh show | nolimit
# Needs LIVE_PREFIX. "nolimit" deletes "log-opts" (the fixture sets max-size 10m, max-file 2) and restarts the inner Docker.
set -euo pipefail
for m in m1 m2 m3 m4; do
  c=$LIVE_PREFIX-$m
  if [ "$1" = nolimit ]; then
    docker exec "$c" cat /etc/docker/daemon.json |
      python3 -c 'import json,sys; conf=json.load(sys.stdin); conf.pop("log-opts", None); print(json.dumps(conf))' |
      docker exec -i "$c" sh -ec 'cat > /etc/docker/daemon.json'
    docker exec "$c" systemctl restart docker
    for _ in $(seq 60); do docker exec "$c" docker info >/dev/null 2>&1 && break; sleep 1; done
  fi
  echo "$m daemon.json: $(docker exec "$c" cat /etc/docker/daemon.json)"
  echo "$m docker info LoggingDriver: $(docker exec "$c" docker info --format '{{.LoggingDriver}}')"
done
