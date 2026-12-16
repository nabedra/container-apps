#!/bin/sh
# FT-017: runs INSIDE m4 (copied to /tmp/ft017-sample.sh, started with `docker exec -d`). Every 5 s it writes to
# /tmp/ft017-ps.tsv (tmpfs, not on the filesystem under test) one block of lines, all with the same epoch:
#   <epoch>|P|<id>|<name>|<status text of docker ps>|<nca.alloc label>      one per `docker ps -a` row
#   <epoch>|I|<id>|<nca.alloc>|<state>|<StartedAt>|<ExitCode>|<FinishedAt>   one per container, from docker inspect
# The loop ends when /tmp/ft017-stop-sample exists.
out=/tmp/ft017-ps.tsv
: >"$out"
rm -f /tmp/ft017-stop-sample
while [ ! -e /tmp/ft017-stop-sample ]; do
    t=$(date +%s.%N)
    docker ps -a --no-trunc --format '{{.ID}}|{{.Names}}|{{.Status}}|{{.Label "nca.alloc"}}' | sed "s/^/$t|P|/" >>"$out"
    ids=$(docker ps -aq --no-trunc)
    if [ -n "$ids" ]; then
        # shellcheck disable=SC2086
        docker inspect --format '{{.Id}}|{{index .Config.Labels "nca.alloc"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.ExitCode}}|{{.State.FinishedAt}}' $ids | sed "s/^/$t|I|/" >>"$out"
    fi
    sleep 5
done
