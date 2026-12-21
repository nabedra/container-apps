# COR-106 expectations (written before the first run; not changed afterwards)

Record: "Event list filters by type and cursor", as printed by `python3 ~/nca123/bin/show.py COR-106`. The record's own text is binding; the
"earlier reading" in the task (5 machines in sim, 500 events of 12 types, 50 combinations x 5 nodes x 20 seeds, an inclusive-cursor mutant)
agrees with it and nothing was added to it.

## Readings (no table covers the first four)

1. `GET /v2/events` is `GET /v3/events` (README row 1). `nca events list` is `nca events` (v3.md: "`nca events [--types T,...] [--cursor N]
   [--limit N] [--follow] [--daemon]` -> `GET /v3/events`"); there is no `list` word. `--json` prints `{"items": [...], "next_page_token": null}`
   with the items of every page.
2. "Simulated cluster, 3 voters and 2 members, 20 seeds" (INPROCESS.md): the live cluster, five controller machines m1..m5. m1 inits, m2 and m3 join
   as controllers (3 voters), m4 and m5 join as controllers and become the two warm standbys (`daemon/src/cluster/mod.rs` "Keep up to two warm
   standbys"; `nca status` says `role` voter, standby or member). A worker would be a "member" too but answers `403` on `/v3/events`, so it cannot
   return a sequence; the two members are standbys, which hold the replicated event log and serve `/v3/events` (`daemon/src/api/v2/events.rs`
   header). The role of each node is read from `nca --json status` before the first seed and written in the log.
3. "20 seeds": seeds 1..20 on ONE cluster, one after the other. A seed has its own batch of 500 events that it makes (its log is the events after
   its start cursor `B`; `B` is the newest committed id before the seed starts). The cluster is not rebuilt per seed, so ids keep growing
   (the 20th seed starts above 9,000). "From one full read at `limit=1000`" is read from `cursor=B`, no types, through m1; it holds the seed's 500
   events. A seed's cursors are drawn in `[B, H]` (`H` is the newest id after the batch).
4. "Generate 500 events of at least 12 types": exactly 500 committed events after `B` (`H - B = 500`), made by deploys (scale up and down of busybox
   pods that exit at once on SIGTERM), job runs (ok, failing, cancelled), one `docker kill` of a pod, an app stop and removal, and a top-up of
   `app.updated` events (env change of an app at `scale=0`, one event each) to land on 500. The 12 types are counted from the log.
   `usage.*`, prices and costs are not used (release 1.2.3 replaces them); no sentence of the record is about them, so nothing is left out.
5. "`timestamp` (integer Unix milliseconds on the wire)": the JSON value is an `int` (not float, string or bool) and lies between the host time
   when the seed started minus 60 s and the host time when its reads ended plus 60 s (the machines share the host clock).
6. "`data` non-empty": a JSON object with at least one key. "`cluster_id` non-empty": a string equal for all events and to the cluster's id.
7. "`app_id` and `machine_id` are null for an event with no such subject": by the table of v2.md section 12.2: `app.*` have an app and no machine;
   `machine.*` have a machine and no app; `pod.*` have both; `run.*` take any of the two as null or a string. Other types must carry strings or null.
8. "Read up to the newest cursor" for the watch: the watch yields as many events as the oracle holds for that combination, and then nothing more
   for 2 s; it is closed. Its events are compared field by field (`timestamp` as integer ms of the SDK's datetime).

## What is run (per seed, seeds 1..20; seed 0 is a rehearsal of the harness on the same cluster and is not counted)

1. `B` = newest id (header `X-NCA-Event-Cursor` of a `follow=true` request on m1). Make events; wait until the 5 nodes report the same newest
   id and it did not move for 10 s; top up to exactly 500; wait again 6 s. `H` read on all 5 nodes: equal.
2. Oracle: `GET /v3/events?cursor=B&limit=1000`, all pages (one page expected), through m1. Checks on the oracle: ids strictly increasing,
   all `> B`, 500 events (contiguous ids is reported, not graded), at least 12 distinct types, and every event has the 8 keys, `id == cursor`,
   `type`, `timestamp`, `cluster_id`, non-empty `data`, readings 5 to 7.
3. 50 combinations drawn by `random.Random(seed)`: cursor (25 % `B`, 10 % `H`, 5 % `H-1`, else uniform in `[B, H]`), type list (12 % empty = all;
   else 1 to 6 exact catalog names drawn from the types present, in 10 % of the lists also one catalog type that has no event in the log),
   limit (combination 0 is 1, 1 is 1000, 2 is 2; else 70 % a draw from 1, 2, 3, 5, 7, 10, 16, 25, 64, 100, 128, 250, 499, 500, 501, 999, 1000
   and 30 % uniform in 1..1000).
4. For each combination and each of the 5 nodes (5 threads, one connection each), read all pages: the first request has `types`, `cursor`, `limit`;
   the others `types`, `limit` and `page_token` of the previous page, until `next_page_token` is null. Expected sequence = the oracle's events with
   `id > cursor` and a type in the list (all when the list is empty), compared as whole JSON objects, in order.
   Per sequence it must hold: equal to the expected sequence (so no event at or below the cursor, none of another type, no duplicate, no gap, in
   increasing order), and the page loop ends (no repeated token, at most 5,000 pages).
   Count per seed: 50 x 5 = 250 sequences, expected 250 of 250 equal. Pass over 20 seeds: 5,000 of 5,000.
5. Extra, not graded: the concatenated bytes of the pages of one combination hashed, equal on the 5 nodes (reported as a count of 50 per seed).
6. For 5 of the 50 combinations of the seed (4 drawn from the ones whose expected sequence is not empty, 1 from all), on 5 different nodes (one
   each, a permutation drawn by the seed): `nca --json events [--types T] --cursor C` run on that machine (exit 0, items equal to the expected
   sequence), and `cluster.watch(events=T or None, cursor=C)` of the SDK of this clone, endpoint of the same node, from the client container
   (events equal to the expected sequence, then nothing for 2 s). The CLI reads with the daemon's default page size; the watch is a stream.
   Count: 5 CLI and 5 watch per seed, 100 and 100 over 20 seeds.

## Negative control

`inclusive-cursor.patch`: one line in `scan_snapshot` (`daemon/src/events/mod.rs`): `WHERE seq > ?1` becomes `WHERE seq >= ?1`, so the cursor
is inclusive. Built from `dc345086` with `~/nca123/bin/mutant`. The same `check.py` (same code, same draws), seeds 1..3 on a new cluster with the same
5 machines running the mutant (a control of 3 seeds, because it must only show the failure; the product run has all 20). Expected: in every control
seed some sequences are not equal to the oracle's, at least some of them contain a duplicate id (an id twice in one sequence, or the event with the
cursor's id), counted; the oracle's own read (the same code) is filtered with `id > cursor`, so the strict reading is kept in the check itself.
A sequence whose page loop gets a repeated token (limit 1 with an inclusive cursor repeats the token) counts as unequal and as a duplicate case,
and is cut off at the first repeat.

## Cluster time

About 3 minutes per seed (about 380 events of pod churn, jobs, a kill, a top-up, 250 sequences, 5 CLI reads, 5 watches), so about 60 to 70 minutes
for the 20 seeds, plus about 8 minutes to bring five machines up and join them, plus the rehearsal. That is over 60 minutes: the note says so. Nothing
is cut from the product run (no seed, no combination, no node). The control has 3 seeds in place of 20.

## Bounds fixed before the run

Equality is exact (whole JSON objects). Timestamps: window of the reading 5. No timing bound is part of the record; `uptime` is written beside
seed starts and ends.
