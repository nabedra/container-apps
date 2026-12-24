#!/bin/sh
# A pod of FT-203. Its faults are held by the process: a restart of the container clears them.
# It takes STOP_DELAY seconds to stop, so that a restart is long enough to overlap with another one.
stop() {
  echo "proc term"
  sleep "$STOP_DELAY"
  echo "proc exit"
  exit 0
}
trap stop TERM INT
rm -f /tmp/fail-live /tmp/closed /tmp/failed /tmp/healed /tmp/said
cut -d' ' -f1 /proc/uptime >/tmp/started
echo "proc start"
if [ "$MODE" = tcp ]; then
  # TCP check: the fault is a closed port in a container that keeps running.
  pid=
  while :; do
    if [ -e /tmp/closed ]; then
      if [ -n "$pid" ]; then
        kill "$pid"
        wait "$pid"
        pid=
        echo "port closed"
      fi
    elif [ -z "$pid" ]; then
      httpd -f -p 8080 -h /www &
      pid=$!
      echo "port open"
    fi
    sleep 1 &
    wait $!
  done
fi
httpd -f -p 8080 -h /www &
wait $!
