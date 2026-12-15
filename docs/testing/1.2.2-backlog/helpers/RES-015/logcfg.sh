#!/usr/bin/env bash
# RES-015: print the name and HostConfig.LogConfig of every container in the inner Docker of the four machines of this cluster.
# Usage: logcfg.sh [watch-job]   needs LIVE_PREFIX. With "watch-job" it polls up to 150 s until a container labelled nca.op=job
# exists on some machine, then prints all containers once more.
set -uo pipefail
dump() {
  for m in m1 m2 m3 m4; do
    c=$LIVE_PREFIX-$m
    for id in $(docker exec "$c" docker ps -a -q); do
      docker exec "$c" docker inspect "$id" --format "$m {{.Name}} op={{index .Config.Labels \"nca.op\"}} image={{.Config.Image}} {{json .HostConfig.LogConfig}}"
    done
  done
}
if [ "${1:-}" = watch-job ]; then
  for _ in $(seq 150); do
    for m in m1 m2 m3 m4; do
      [ -n "$(docker exec "$LIVE_PREFIX-$m" docker ps -q --filter label=nca.op=job)" ] && { dump; exit 0; }
    done
    sleep 1
  done
  echo "no job container seen"; exit 1
fi
dump
