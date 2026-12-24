#!/bin/sh
# Runs inside a machine container (check.py copies it to /tmp/c215-sampler.sh and starts it detached).
#
# /tmp/c215-ps.log      one block per sample of `docker ps -a` of the machine's own Docker:
#                       "<start> <container id> <state> <name> <nca.alloc label>" lines, then "<start> END <end>"
#                       (epoch seconds, nanosecond resolution), about every 0.5 s.
# /tmp/c215-env.log     one line "<container id> <hash>" per container, written the first time the container is
#                       seen: the first 12 hex characters of the SHA-256 of the value of its environment variable S
#                       (the SHA-256 of the empty string, e3b0c44298fc, when it has none). The value itself is
#                       never written anywhere. A container's environment cannot change once it exists.
# /tmp/c215-events.log  `docker events` of the machine as JSON, one object per line.
echo $$ > /tmp/c215.pid
: > /tmp/c215-env.log
docker events --filter type=container --format '{{json .}}' > /tmp/c215-events.log 2>&1 &
echo $! > /tmp/c215-ev.pid
seen=" "
while :; do
  t=$(date +%s.%N)
  docker ps -a --no-trunc --format '{{.ID}} {{.State}} {{.Names}} {{.Label "nca.alloc"}}' > /tmp/c215-cur.txt 2>/dev/null
  while read -r id state name alloc; do
    echo "$t $id $state $name $alloc"
    case "$seen" in
      *" $id "*) ;;
      *)
        seen="$seen$id "
        h=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" 2>/dev/null </dev/null | sed -n 's/^S=//p' | tr -d '\n' | sha256sum | cut -c1-12)
        echo "$id $h" >> /tmp/c215-env.log
        ;;
    esac
  done < /tmp/c215-cur.txt
  echo "$t END $(date +%s.%N)"
  sleep 0.5
done >> /tmp/c215-ps.log 2>&1
