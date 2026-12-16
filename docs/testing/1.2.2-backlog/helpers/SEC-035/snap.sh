#!/bin/bash
# Runs inside a controller container: one line per table of the replicated state (rows, hash of the sorted rows),
# the last Raft log index and the applied index.
DB=/var/lib/nca/state.db
for t in $(sqlite3 -readonly $DB "select name from sqlite_master where type='table' and name not like 'sqlite_%' order by 1"); do
  c=$(sqlite3 -readonly $DB "select count(*) from \"$t\"")
  h=$(sqlite3 -readonly $DB "select * from \"$t\"" | LC_ALL=C sort | sha256sum | cut -c1-16)
  echo "T $t $c $h"
done
echo "raft_last $(sqlite3 -readonly /var/lib/nca/raft.db 'select max(idx) from log')"
