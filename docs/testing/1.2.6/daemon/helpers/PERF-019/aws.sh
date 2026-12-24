#!/usr/bin/env bash
# minutes: 50
# timed: yes
# PERF-019: written anew (the 1.0.0 driver spoke an API that is gone). Three controllers of the 1.2.5 fixture,
# then k3s (1 server, 2 agents, its bundled Traefik) on the same machine with the fixture removed.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
export FIX_PREFIX=nca-p19 FIX_SUBNET=172.31.163 FIX_WORK=$HOME/nca127/live-nca-p19
SHARED=docs/testing/1.2.5/daemon/helpers/shared
docker pull -q python:3.11-slim-bookworm >/dev/null
trap 'bash "$SHARED/cluster.sh" down; docker ps -aq --filter name=^p19k- | xargs -r docker rm -f -v >/dev/null; docker network rm p19k >/dev/null 2>&1' EXIT
for v in a b; do
    printf 'FROM busybox:stable\nRUN echo %s >/id\n' "$v" | docker build -q -t "p19:$v" - >/dev/null || exit 1
done
bash "$SHARED/cluster.sh" up --binary "$NCA_BIN" --controllers 3 --workers 0 </dev/null || exit 1
eval "$(bash "$SHARED/cluster.sh" env)"
timeout 2400 python3 -B "$HELPERS/PERF-019/run.py" "$OUT"
