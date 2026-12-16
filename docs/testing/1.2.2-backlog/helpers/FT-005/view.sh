#!/bin/sh
# FT-005: runs INSIDE a machine container (`docker exec -i M sh -s < view.sh`). Prints what the machine has on its disk about the
# Raft log: the first line says how it was read (direct: sqlite3 -readonly on the live files; copy: the files copied to /tmp
# first, which is what works on a full filesystem whose shared-memory file cannot be rebuilt), then the last log index, the stored
# `committed`, `vote` and `sm_applied` values (JSON), then systemd's restart counter and state of the daemon.
D=/var/lib/nca
SQL="select ifnull(max(idx),0) from log; select ifnull((select value from meta where key='committed'),''); select ifnull((select value from meta where key='vote'),''); select ifnull((select value from meta where key='sm_applied'),'');"
out=$(sqlite3 -readonly "$D/raft.db" "$SQL" 2>/dev/null)
if [ -n "$out" ]; then
    src=direct
else
    rm -rf /tmp/ft005-snap
    mkdir -p /tmp/ft005-snap
    cp -p "$D"/raft.db* /tmp/ft005-snap/ 2>/dev/null
    out=$(sqlite3 -readonly /tmp/ft005-snap/raft.db "$SQL" 2>/dev/null)
    src=copy
fi
echo "$src"
echo "$out"
systemctl show nca -p NRestarts -p ActiveState
