#!/bin/sh
# Runs inside a machine container (copied to /tmp/e19-sampler.sh by check.py).
# /tmp/e19-ps.log: one block per sample, lines "<start> <container id>|<state>|<name>|<nca.alloc label>" from
# `docker ps -a` of the machine's own Docker, then "<start> END <end>" (epoch seconds, nanosecond resolution).
# /tmp/e19-events.log: `docker events` as JSON, one object per line.
echo $$ > /tmp/e19.pid
docker events --format '{{json .}}' > /tmp/e19-events.log 2>&1 &
echo $! > /tmp/e19-ev.pid
while :; do
  t=$(date +%s.%N)
  docker ps -a --no-trunc --format '{{.ID}}|{{.State}}|{{.Names}}|{{.Label "nca.alloc"}}' | sed "s/^/$t /"
  echo "$t END $(date +%s.%N)"
  sleep 0.8
done > /tmp/e19-ps.log 2>&1
