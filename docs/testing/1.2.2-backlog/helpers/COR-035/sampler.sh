#!/bin/sh
# Runs inside a machine container (copied to /tmp/c35-sampler.sh by check.py).
# Writes /tmp/c35-ps.log: one block per sample, lines "<start> <container id> <state> <nca.alloc label>"
# from `docker ps -a` of the machine's own Docker, then "<start> END <end>" (epoch seconds, nanosecond
# resolution). Writes /tmp/c35-events.log: `docker events` as JSON, one object per line.
echo $$ > /tmp/c35.pid
docker events --format '{{json .}}' > /tmp/c35-events.log 2>&1 &
echo $! > /tmp/c35-ev.pid
while :; do
  t=$(date +%s.%N)
  docker ps -a --no-trunc --format '{{.ID}} {{.State}} {{.Label "nca.alloc"}}' | sed "s/^/$t /"
  echo "$t END $(date +%s.%N)"
  sleep 0.8
done > /tmp/c35-ps.log 2>&1
