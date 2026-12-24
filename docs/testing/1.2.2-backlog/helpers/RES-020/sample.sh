#!/bin/sh
# Runs on a controller: about twice a second, one read transaction on state.db, one line:
#   before_ms after_ms A|applied F|floor H|event_seq E|count|min|max O|seq|stamped_ms C|webhook|cursor ...
while [ ! -f /tmp/stop-sample ]; do
    t0=$(date +%s%3N)
    r=$(sqlite3 -readonly -cmd '.timeout 2000' /var/lib/nca/state.db "BEGIN;
SELECT 'A', log_idx FROM applied;
SELECT 'F', COALESCE((SELECT value FROM state_meta WHERE key='event_floor'), 0);
SELECT 'H', COALESCE((SELECT value FROM state_meta WHERE key='event_seq'), 0);
SELECT 'E', count(*), min(seq), max(seq) FROM event;
SELECT 'O', seq, ts FROM event ORDER BY seq LIMIT 1;
SELECT 'C', webhook, seq FROM webhook_cursor ORDER BY webhook;
COMMIT;" 2>&1 | tr '\n' ' ')
    t1=$(date +%s%3N)
    echo "$t0 $t1 $r"
    sleep 0.5
done
