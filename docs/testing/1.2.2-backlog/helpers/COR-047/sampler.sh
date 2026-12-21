#!/bin/sh
# Runs inside a machine container (copied to /tmp/c47-sampler.sh by check.py).
# Writes /tmp/c47-ps.log: one block per sample, lines "<start> <container id> <state> <nca.alloc label>"
# from `docker ps -a` of the machine's own Docker, then "<start> END <end>" (epoch seconds, nanosecond
# resolution). Writes /tmp/c47-events.log: `docker events` as JSON, one object per line.
echo $$ > /tmp/c47.pid
docker events --format '{{json .}}' > /tmp/c47-events.log 2>&1 &
echo $! > /tmp/c47-ev.pid
while :; do
  t=$(date +%s.%N)
  docker ps -a --no-trunc --format '{{.ID}} {{.State}} {{.Label "nca.alloc"}}|{{.Image}}' | sed "s/^/$t /"
  echo "$t END $(date +%s.%N)"
  sleep 0.3
done > /tmp/c47-ps.log 2>&1
