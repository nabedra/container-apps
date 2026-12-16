# PYCOR-020 Watch yields events after its cursor

Tree: branch `bl/PYCOR-020` on `73e8d63c` (`backlog/1.2.2`); the product files are unchanged (`git status` of `sdk` and `daemon` is empty after both runs; the control patches a copy in `~/nca123/rel/mut-PYCOR-020`, since removed). Daemon: `~/nca123/rel/nca-99c364ed`, `nca 1.2.2`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9`; the filter and stream code quoted below is read from commit `99c364ed`. SDK 1.2.2 of the clone, `sdk/python/src/nabedra_container_apps`, tree sha256 (relative names and bytes of all `*.py`, sorted) `5dad34491020ae9eea99ca8794a0e339910f3da56fdbe7ba72f919e0caa04104`. The live part ran in the client container of the fixture (Python 3.11.18, 1 CPU, SDK mounted read-only), the scripted part on the host (Python 3.14.4, OpenSSL from Ubuntu). Cluster `nca-bl-pycor020`, subnet `172.31.251`: controllers m1, m2 (ingress) and m4, worker m3, each a systemd container with its own Docker. Load average (1 minute, host) when I started: 14.54; at the start of the product run 5.18, at its end 4.15; control 3.51 to 6.39; at the very end 4.08.

Expectations were written before the run: `helpers/PYCOR-020/expectations.md`. Nothing in it was changed afterwards. Both live runs are the first and only ones; no part was rerun.

## Reading before the run

- `docs/api/v3.md` has no stream section. Line 97 says events keep "the previous methods under `/v3`"; the only event text is the certificate table and "a watch's `types` accept these four types and `certificate.*`". The filter and cursor rules are therefore taken from `docs/api/v2.md` 12.1 and 13.1 with `/v2` read as `/v3` (first row of the reading table). Nothing else in the table applies.
- `cluster.watch(events=, cursor=)` sends `GET /v3/events?follow=true&types=<events joined by commas>&cursor=<n>`. The patterns that exist (`daemon/src/events/mod.rs` `valid_v2_filter`, `type_matches` at `99c364ed`): one of the 40 catalog types (`daemon/src/types.rs`, `event_type::CURRENT`), `*`, and `<prefix>.*` where some catalog type starts with `<prefix>.`. Anything else is `invalid`; at most 64. The `on` of a job uses another matcher (`daemon/src/v3.rs` `matches_event`, a trailing `*`).
- `apps.deploy` is `cluster.deploy(App(...))`, a scale change is a deploy of the same app with another `scale`; machine labels are `cluster.machines.label()` (`POST /v3/machines/{id}:label`). The catalog has no event for a label change.
- The record's `Event` has 8 fields; the 1.2.2 SDK class has two more (`job_id`, `run_id`). The raw envelope of the daemon has exactly the 8 keys (all 270 events), and the two extra attributes were `None` on all of them.
- Not covered by the reading table or v3.md: the event envelope and the cursor header (`X-NCA-Event-Cursor`) are described only in v2.md.

## What was run

`helpers/PYCOR-020/live_check.py` (31 rows) in two phases, `scripted.py`, `mutate.py`, `run.sh`.

Cause (the whole run took 607 s; the cause steps add up to 547 s, about 30 s of each scale-down being the default `stop_timeout` of a busybox `sleep`): app `pc20-sc` (busybox `sleep 3600`, `reserved_cpu` 0.05, 32 Mi, no port) deployed at `scale=0` before C; C = 9, the head read with a raw request (`X-NCA-Event-Cursor`). Then 20 deploys of `pc20-sc` with `scale` 4, 0, 4, 0 ..., after every 4th one a deploy of a new app `pc20-o<k>` with `scale=2` (5 in all) and one `machines.label` (5 in all, m1, m2, m3, m4, m1). Calls made: 26 deploys (the first is the setup deploy before C, so 25 came after it), 5 label calls, and 1 more deploy (`pc20-n`) for the `cursor=None` part; 55 raw reads (page reads and head reads).

Events caused, from the raw log: 270 (ids 10 to 279, all distinct, contiguous). By type: `app.created` 5, `app.ready` 15, `app.updated` 20, `pod.scheduled` 50, `pod.started` 50, `pod.ready` 50, `pod.draining` 40, `pod.stopped` 40. By step: a scale-up to 4 caused 14 events each (10 times: `app.updated`, 4 x scheduled, started, ready), a scale-down to 0 caused 9 (10 times: `app.updated`, 4 x draining, stopped), a new app at scale 2 caused 8 (5 times: `app.created`, 2 x 3 pod events, `app.ready`), a label change caused 0 (5 times; a quiet second after each call). 10 x 14 + 10 x 9 + 5 x 8 = 270. The table of events per step is in `assets/PYCOR-020/product/run.log`.

Reference: the raw log, `GET /v3/events?cursor=9&limit=100` and `page_token` until `next_page_token` is null (3 pages, 270 events), read with `http.client` and `ssl` trusting only the CA of the key, no SDK code. Read from m1 and again from m4: the same 270 ids. Everything below is compared with it. `assets/PYCOR-020/product/reference.json` holds the 270 envelopes, `ids.tsv` id, type, app and machine of each.

## Sentences of the criteria (product run, `assets/PYCOR-020/product/`, 31 of 31 rows OK)

1. "at least 200 events (20 scale changes through `apps.deploy`, 5 other deploys, 5 machine label changes)": observed true. 20 scale changes, 5 other deploys and 5 label calls were made, and 270 events were committed. The 5 label calls caused none of them; the 200 are reached by the deploys alone.
2. "A sync watch from C stopped after as many events and a second watch from C on another controller yield identical id sequences with strictly increasing cursors": observed true. A watch from C on m1 and one on m4 each yielded exactly the 270 reference ids in order (ids 10 to 279). For all 270 events on both, `cursor` equals `id`, and the 8 fields (`id`, `cursor`, `type`, `timestamp` to the millisecond, `cluster_id`, `app_id`, `machine_id`, `data`) equal the raw envelope. They then kept waiting: for 3 s neither ended nor raised and received no event, and `close()` ended each normally in 0.091 s and 0.020 s.
3. "with `events` set to one exact type both yield exactly that subset": observed true. `events=["app.updated"]` from C on m1 and on m4: the 20 `app.updated` ids of the reference, nothing else for 2 s afterwards. Also `events=["pod.*"]`: the 230 reference ids whose type starts with `pod.` on both, nothing else afterwards.
4. "An `async for` watch beside an asyncio task ticking every 10 ms yields the same sequence with no tick gap above 100 ms": observed true. The watch from C on m2 yielded the 270 reference ids in 0.079 s (construction 5.6 ms, built before the window). Three windows of 5 s each, one after the other, the ticker sleeping 0.01 s and recording the time between wake-ups: alone before 488 ticks, median 10.2 ms, largest gap 11.3 ms, load 5.00 to 4.76; with the watch 487 ticks, median 10.3 ms, largest 11.4 ms, no gap above 100 ms, load 4.76 to 4.78 (the watch kept waiting for the next event for the rest of the window); alone after 487 ticks, largest 11.1 ms, load 4.78 to 4.95. No gap above 100 ms in any window, so there was nothing to explain with the ticker alone. The bound was not changed. See "Not covered" for what this window did and did not stress.
5. "A watch from the 100th event's cursor yields the 101st onwards": observed true. The 100th event the first watch yielded has `cursor` 109, equal to the raw 100th id. A new watch from 109 yielded exactly the other 170 reference ids, the first being 110. Also from the cursor of event 1 (269 ids, first 11), of event 269 (exactly 279) and of event 270 (nothing in 2 s).
6. "A watch with `cursor=None` yields none of the 200 earlier events": observed true. Raw heads read before and after `cluster.watch()` were 279 and 279 on m1 and on m4, and `watch.cursor` was 279 on both: established before any new event, and not below the last of the 270 earlier events (id 279). Then `pc20-n` (`scale=2`) was deployed 17 ms (m1) and 12 ms (m4) after the watches had returned (the first new event is stamped 31 ms and 26 ms after the return). The raw log after 279 has 8 events (ids 280 to 287); both watches yielded exactly those 8, no event at or before 279 and none of the 270 earlier ids. The 8 events came over the already open streams while the deploy took 15 s to be ready, so a waiting watch was also seen to receive events.
7. "Negative control: a build that yields events at or before the cursor fails": observed true, see below.
8. The statement of the spec that the patterns are sent as given: observed true in `scripted.py` (scripted endpoint, `assets/PYCOR-020/scripted/run.log`): `watch(events=["app.updated","pod.*","*"], cursor=7)` sent `follow=true`, `types=app.updated,pod.*,*`, `cursor=7`, on `for` and on `async for`. A stream that sends 6, 7, 8, 8, 7, 9 yields 8, 9 only (ids not above the cursor 7 and repeated or backward ids are dropped), the next connection asks `cursor=9`, and the watch then waits until closed. 8 of 8 rows OK. The live runs also show the filters reaching the daemon (the exact and the pattern subsets above).

## Negative control

`mutate.py` patches a copy (`cp -rL`) of the SDK: the cursor sent on every open is `max(0, cursor - 3)`; a watch without a cursor reopens its stream 3 below the head the server names; the line that drops an event whose id is not above the last yielded one is removed (diff in `assets/PYCOR-020/scripted/mutant.diff`; copy tree sha256 `7b46ce62e2fac03dcbeb7afe2c894910c366be79243932931986d86e6bca8c6e`). The same `live_check.py`, phase `observe`, on the same C and reference and the same cluster: exit 1, 20 of 30 rows FAIL.
- `P3 sync from C on m1: ids: got 270 want 270; missing [277, 278, 279]; extra [7, 8, 9]` (the same on m4): the three events at or before C (ids 7, 8, 9; C is 9) are yielded first and the field comparison fails for all 270 (`0 of 270 events equal`).
- `P7 watch from the cursor of event 100 ...: cursor 106 ... extra [104, 105, 106, 107, 108, 109]; first [104]`: the resume yields events at or before its cursor.
- `P8 cursor=None on m1 yields none of the 270 earlier events: events at or before the cursor 287: [285, 286, 287]` (the same on m4). These three earlier events are from the 8 events of the product run's own `pc20-n` burst, which lie before the control's cursor 287, not among the 270; the row fails on its part "no event at or before the cursor". Its set check (`ids that are in the earlier set`) was empty for this reason.
- The same mutant fails 8 of 8 rows of the scripted part (`[6, 7]` instead of `[8, 9]`, `cursor=4` on the wire instead of 7).
Rows that still passed on the mutant: the two watches agree with each other, the filtered watches (the filter hides the events at the front), the bracket of `watch.cursor` by raw heads, and the tick-gap row, whose window was cut short (24 ticks): the mutant's 270th event is not the last one, so the next read returned at once; this row means nothing for the control. The failing rows are the ones that name the control.

## Not observed, and limits

- The 3 controllers were m1, m2 and m4 of a fixture cluster; the sync watches ran on m1 and m4, the async one on m2. m3 (worker) was not asked, and no in-process test cluster was used.
- The async watch was compared with the ticker on a replay of 270 events that took 79 ms; the stream was then idle for the rest of the 5 s window. A window with events committed live during the iteration (for instance the 20 scale changes) was not run, so a block that needs trickling events was not exercised. A block of more than 100 ms inside the 79 ms of iteration, or in the wait, would have shown.
- `cluster.watch()` itself (the open, 5.6 ms here) is a blocking call by design; only the iteration is asynchronous.
- A filter name the daemon refuses (`invalid`), more than 64 patterns, the retention trim (`CursorExpiredError`, PYFT-010) and a cut stream on the live daemon were not tried.
- The label changes caused no events; the record's 5 label changes therefore add calls, not events. A label event is not in the catalog.
- The pass criteria do not say which controller the first watch uses or whether a watch must be established while the events are committed; the replay of an already committed log from C was what was compared.

## Product defects

None found. `docs/api/v3.md` has no section for `GET /v3/events` and the cursor header; the rules are in v2.md (documentation gap, not a code defect).

## Rerun

With a fixture cluster up (`LIVE_PREFIX=nca-bl-pycor020 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t`, `NCA_BIN=~/nca123/rel/nca-99c364ed`, `live prepare`, `live enroll`):

    bash docs/testing/1.2.2-backlog/helpers/PYCOR-020/run.sh scripted
    bash docs/testing/1.2.2-backlog/helpers/PYCOR-020/run.sh product
    bash docs/testing/1.2.2-backlog/helpers/PYCOR-020/run.sh control    # after product, same cluster

Assets: `assets/PYCOR-020/scripted/` (`run.log`, `mutant.diff`), `product/` (`stdout.log` with uptime at start and end, `run.log`, `summary.json` with the three tick windows and the events per step, `reference.json`, `ids.tsv`), `control/` (`stdout.log`, `run.log`, `summary.json`).

## Verdict

PASS. Two watches from one cursor, on two controllers, yield the same 270 events as the raw event log, in strictly increasing cursor order. With one exact type and with `pod.*` both yield exactly that subset. An `async for` watch beside a 10 ms ticker yields the same events with no gap above 11.4 ms. A watch from the 100th event starts at the 101st, and one with no cursor yields only what is committed after the call. The control that starts before the cursor yields earlier events and fails.

Label changes commit no event in 1.2 (the event catalog has none for them), so the 200 events come from the 25 deploys, which caused 270.
