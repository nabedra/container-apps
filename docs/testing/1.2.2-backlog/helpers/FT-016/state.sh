#!/bin/sh
# Runs INSIDE the watched machine (copied to /tmp/ft016/state.sh): one line per container of the
# allocation $1, any state: "epoch alloc id status started_at exit_code health". `health` is `up` when
# the app inside the running container answers HTTP 200 on http://127.0.0.1:8080$2 (busybox wget run
# in the container), `down` when it does not, `none` when the container is not running. It needs no
# voter and no cluster API: only the machine's own Docker.
alloc=$1
path=$2
for c in $(docker ps -aq --filter "label=nca.alloc=$alloc"); do
    s=$(docker inspect -f '{{.State.Status}} {{.State.StartedAt}} {{.State.ExitCode}}' "$c" 2>/dev/null) || continue
    set -- $s
    h=none
    if [ "$1" = running ]; then
        if docker exec "$c" wget -q -T 1 -O /dev/null "http://127.0.0.1:8080$path" 2>/dev/null; then h=up; else h=down; fi
    fi
    echo "$(date +%s.%N) $alloc $c $1 $2 $3 $h"
done
