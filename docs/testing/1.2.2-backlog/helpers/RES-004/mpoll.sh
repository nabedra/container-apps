#!/bin/sh
# RES-004: runs INSIDE machine m1 (docker exec -d <m1> sh /tmp/res004-mpoll.sh MACHINE_ID).
# Every 0.2 s one line in /tmp/res004-mpoll.log: <epoch seconds> M=<1 while the machine ID is in `nca machines`, 0 when
# it is not, -1 when the command gave no answer> until /tmp/res004-mpoll.stop exists.
ID=$1
OUT=/tmp/res004-mpoll.log
: > $OUT
rm -f /tmp/res004-mpoll.stop
while [ ! -e /tmp/res004-mpoll.stop ]; do
  t=$(date +%s.%N)
  j=$(nca --json machines 2>/dev/null)
  if [ -z "$j" ]; then m=-1; else m=$(printf '%s' "$j" | grep -c "\"id\": *\"$ID\""); fi
  echo "$t M=$m" >> $OUT
  sleep 0.2
done
