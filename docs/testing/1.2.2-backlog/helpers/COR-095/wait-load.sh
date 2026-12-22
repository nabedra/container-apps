#!/usr/bin/env bash
# The load gate of the timed part: wait until the 1-minute load average is below 8, checking every 30 s for up to 30 minutes.
# Prints the load of every check; exits 0 when the gate opened, 1 when it did not (the run then goes on and says so).
for i in $(seq 0 60); do
    l=$(cut -d' ' -f1 /proc/loadavg)
    echo "$(date -u +%H:%M:%S) load1 $l"
    if awk -v l="$l" 'BEGIN{exit !(l < 8)}'; then echo "gate open"; exit 0; fi
    sleep 30
done
echo "gate not open after 30 minutes"
exit 1
