# VLINK-002: the website can use the whole API through the link

First check of the record, run on 2026-12-22 (times are UTC). No verdict here.

## For the orchestrator: two readings to decide

1. **(1) "apart from IDs, names, times and measured quantities".** 35 of 38 answer pairs are equal under the
   classes fixed before the run. The other 3 (run job, read run, list runs) differ in one field,
   `job_incarnation`: `5` direct, `13` through the link. The field is the job's incarnation, the cluster revision
   at which the job was declared (`daemon/src/api/v2/runs.rs:57-64`), so I read it as an ID. My list in
   `EXPECTED.md` names `incarnation` and not `job_incarnation`; I did not change it after the run.
2. **Specification "the status, the headers and the body that a direct client would get"**, and
   `docs/api/v3.md` "The answer has the status, headers and body a direct client would get". Through the link no
   answer has a `date` header (38 of 38 direct answers have one), and the two log answers lack
   `transfer-encoding: chunked`. No other header name or value differs. Read literally the sentence does not
   hold for these two headers; I read them as headers of the connection, not of the API's answer.

## What ran

| | |
|---|---|
| Product | `release/1.2.5` at `8a44782f`; no product change since `5b6b96b6` (`git diff --stat` on `daemon sdk scripts aws-handler` is empty) |
| Build under test | `~/nca127/rel/nca-125-5b6b96b6`, SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)` |
| Added-route build | `8a44782f` + `probe.patch`, SHA-256 `b4014a9733eacdd5046431591e5b707e122618ec30085cc1cb020143865664bd` |
| Control build | `8a44782f` + `control.patch` (added route and `PARALLEL = 1`), SHA-256 `047ebeed386cdb964fdeb38d837d6cb42158ffb2d929fab8c0a51095b8a92415` |
| Cluster | Shared fixture: 3 controller machines (`nca-l2-*`) behind the firewall, `nca setup` with a token of scope `admin`, test website answering at once; one fresh cluster per build |
| Direct client | `clients.Direct` in a container at `172.31.182.30`, on the cluster's network |
| Expectations | `helpers/VLINK-002/EXPECTED.md`, committed before the first run (`eb22062e`; `6565b94e` changed only how `run.sh` starts Python) |
| Order | release build 15:39 to 16:19, added route 16:33 to 17:07, control 17:07 to 17:35. Each once; nothing rerun |

The laptop was loaded by other runs. The check waited up to 30 minutes for a 1-minute load below 8 before (2) and
(5) and then ran anyway.

## Tester's reading, sentence by sentence

| Sentence of the pass criteria | Observed |
|---|---|
| Cluster, firewall and website of VLINK-001, a link of scope `admin`, a direct client inside the network | True: link `connected`, scope `admin`; direct client at `172.31.182.30` |
| (1) One list of requests is sent twice on fresh names, direct and through the link: deploy ... an `Idempotency-Key` reused with another body | True: 38 compared requests in each pass, names `vd*` and `vl*`; every item of the list is among them. No wait ran out |
| Both give the same sequence of statuses and error codes | True: 38 of 38, among them 201 for the run, 400 `invalid`, 404 `not_found` twice, 409 `conflict` |
| ... and the same JSON fields and values apart from IDs, names, times and measured quantities | Fields: the same in all 38. Values: the same in 35; 3 differ in `job_incarnation` only (reading 1 above) |
| (2) 100 ms numbered lines for 60 s, read by `tail=100` every 2 s, skipping those had: every line, once and in order | True: kept exactly `line 1` to `line 600`, none twice, none missing. 52 reads, all 200; 18 before the first line; each full window held at least 74 lines already had. App: mean gap 100.22 ms (min 0, max 845), first to last 60.033 s. Reads 1.387 to 2.037 s apart (one gap below the 1.5 s I had set), slowest answer 2,451 ms. Load: 43.4 at the start, 27.1 at the end |
| (3) A log read with `follow` is refused with `400` | True: 400 `invalid`, "follow: a cluster link carries no streams; read a log again with tail, and events from their cursor". Same for events, run logs and `follow=false` |
| (3) A log read of more than 4 MiB returns the error that says to ask for less | True: the direct read of `tail=100000` is 200 with 6,610,893 bytes; through the link 413 `invalid`, "the answer is larger than 4 MiB: ask for less, for example with `tail` or `limit`". `tail=3400` (3,746,800 bytes) is 200, byte for byte the direct body |
| (3) The next request works | True: `GET /v3/info` 200; `tail=10` 200, equal to the direct body |
| (4) A build with `GET /v3/link-probe`, which waits 20 s, answers it through the unchanged website | True: direct 200 after 20.01 s; through the link 200 `{"probe":true}` after 20,559 ms. `website.py` is the file of `8a44782f` (SHA-256 `894ae2f1...`) |
| (5) 20 requests at once, one to the added route: the other 19 are answered within 5 s | True: one answer carried all 20; 19 of 19 were 2xx after 1,254 to 1,469 ms; the added route 200 after 21,279 ms. Load: 33.8 at the start, 31.5 at the end (never below 8) |
| Negative control: a build that carries out the requests one after the other fails (5) | It fails (5): 0 of 19 within 5 s (all 2xx after 20,329 to 20,449 ms). (4) still answered, 20,180 ms. Load: 7.7 at the start, 9.9 at the end |

## Also observed (specification, not the pass criteria)

- 41 `GET` paths, direct and through the link back to back on the same objects: the same status and error code
  for all. Bodies equal except `machine_id` of `/v3/info` (it names the machine that answered: direct `m1`, the
  link's leader `m2`) and `next_page_token` of `/v3/events` (the token is bound to the caller,
  `daemon/src/api/v2/events.rs:144`).
- Events read through the link by their cursor: 84 events in 2 pages, equal to the direct read, cursors rising.
- A website's own `Idempotency-Key` is honoured (the keyed deploy and its reuse).
- Leader changes that the check did not cause: 8 between 15:48:41 and 16:10:44, while the check only waited for
  the load (25 to 54). The link's caller moved with the leader and `link list` read `connected` at the end. None
  during (1), (2) or (3).

## Not covered

- Write routes outside the list (pause and resume of a job, cancel of a run, drain, certificates, invites,
  machine removal, metrics push): VLINK-003 sends one request per route.
- A website that holds calls open; other scopes than `admin`; `If-Match` through a link; more than 32 requests at
  once; an answer of exactly 4 MiB; a request body near the API's limit.

## Assets and how to run it again

`assets/VLINK-002/`, per run (`main`, `probe`, `control`): `<run>.json.gz` (what the check saw, both passes of
(1) with bodies and headers, every read of (2)), `<run>.web.calls.jsonl.gz` (the website's call log),
`<run>.run.log.gz`, `<run>.observe.tar.gz` (journals, audit lines, events); `builds.log`.

```bash
H=docs/testing/1.2.5/daemon/helpers/VLINK-002        # from the clone's root, in a script run with bash -l
bash $H/run.sh main ~/nca127/rel/nca-125-5b6b96b6
~/nca127/bin/build 8a44782f ~/nca127/rel/t-l2/nca-probe $PWD/$H/probe.patch
~/nca127/bin/build 8a44782f ~/nca127/rel/t-l2/nca-control $PWD/$H/control.patch
bash $H/run.sh probe ~/nca127/rel/t-l2/nca-probe
bash $H/run.sh control ~/nca127/rel/t-l2/nca-control
```

## On the commit that ships

Run on 2026-12-23 on the laptop (times are UTC). One run of the check and one of the control. No verdict here; no
attempt of the record used.

| | |
|---|---|
| Product | F, `release/1.2.5` at `982a4fc9`; `git diff --stat` on `daemon sdk scripts aws-handler` to the clone (`c7c3f718`) is empty |
| Build under test | `~/nca127/rel/nca-125-6b8e39dc`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, `nca 1.2.5 (admin API v3)` |
| Added-route build | `982a4fc9` + `probe.patch`, shipping profile, SHA-256 `b88fe7be7b0005f70df78afa8f77195433000983635c91cd953e1be40473baec` |
| Control build | `982a4fc9` + `final/control.patch`, shipping profile, SHA-256 `6bad7cd7f2a8ae493af45b32d800732a65bea76f1c62d87906492a8967f58b04` |
| Fixture | As the first check: 3 controller machines (`nca-l2-*`, `172.31.182.0/24`, platform `198.18.182.0/24`), direct client at `172.31.182.30` |
| Expectations | `helpers/VLINK-002/final/EXPECTED.md`, committed before the first run (`889f66d9`) |
| Order | release 12:58 to 13:09, control 13:09 to 13:43, added route 13:44 to 14:17 (see "Harness") |

### Changed from the committed check

- `final/control.patch`: the same edit made again, because `control.patch` no longer applies to F.
- `final/run.sh`: path, the limit of 8 clusters, and recording of load, disk and CPU throttling. `check.py`,
  `relay.py` and `probe.patch` are unchanged.
- The shared fixture's website has gained the switch `transit_ms` (off) since the first check.

### Texts that conflict, and the reading checked

As in `final/EXPECTED.md`: `job_incarnation` is an ID (`READINGS.md`); `Date`, `Connection`, `Keep-Alive` and
`Transfer-Encoding` are not carried (`docs/api/v3.md`, `READINGS.md`).

### Tester's reading, sentence by sentence

| Sentence of the pass criteria | On F | First check |
|---|---|---|
| Cluster, firewall, website, link of scope `admin`, direct client inside | True: link `connected`, scope `admin` | True |
| (1) One list, direct and through the link | True: 38 compared requests each, no wait ran out | True |
| Same sequence of statuses and error codes | True: 38 of 38 | True |
| Same JSON fields and values apart from IDs, names, times, measured quantities | Fields the same in all 38. Values the same in 34; 3 differ in `job_incarnation` (`5` direct, `13` link); **1, list machines, differs in `raft_role`** of two machines (see below) | 35 equal, 3 `job_incarnation` |
| (2) Every line, once and in order | True: exactly `line 1` to `line 600`. 52 reads, all 200, 17 before the first line; each full window held at least 77 lines already had. Reads 1.958 to 2.041 s apart; slowest answer 13,089 ms (see below). App: mean gap 100.15 ms (0 to 874), 59.988 s. Load 7.93 at the start, 25.38 at the end | 600 of 600; slowest 2,451 ms |
| (3) `follow` is refused with `400` | True: 400 `invalid`, "follow: a cluster link carries no streams; read a log again with tail, and events from their cursor" (logs, events, run logs, `follow=false`) | True |
| (3) More than 4 MiB returns the error that says to ask for less | True: direct `tail=100000` 200, 6,610,893 bytes; link 413 `invalid`, "the answer is larger than 4 MiB: ask for less, for example with `tail` or `limit`" | True |
| (3) The next request works | True: `GET /v3/info` 200; `tail=10` equal to direct; `tail=3400` (3,746,800 bytes) equal to direct | True |
| (4) The added route is answered through the unchanged website | True: direct 200 after 20.01 s; link 200 `{"probe":true}` after 20,809 ms | 20,559 ms |
| (5) The other 19 of 20 are answered within 5 s | True: one answer carried all 20; 19 of 19 2xx after 1,335 to 1,573 ms; added route 200 after 21,273 ms. Load 9.61 at the start (waited 30 minutes, never below 8), 9.38 at the end | 1,254 to 1,469 ms |
| Negative control: one request after the other fails (5) | It fails (5): 0 of 19 within 5 s (all 2xx after 20,218 to 20,418 ms). (4) answered, 20,091 ms. Load 12.25 at the start of (5) after 30 minutes' wait | 0 of 19 |

**`raft_role`.** The direct pass read the machine list at 13:01:26, with `m1` leading. The leader changed to `m3`
at 13:03:28 to 13:03:35, with nothing done to cause it, and the pass through the link read the list at 13:04:17:
`m1` `follower`, `m3` `leader`. A role is not an ID, a name, a time or a measured quantity, so read to the letter
this pair is not equal. The sweep, which reads the same route direct and through the link back to back (13:08),
found it equal.

**Slow reads in (2).** A second leader change, `m3` to `m2`, ran from about 13:05:00 to 13:05:10. The website got
no call from the cluster between 13:04:57.7 and 13:05:10.0; the new leader's first call was given the 7 reads queued
meanwhile. Reads 11 to 16 (answered after 13.1 down to 3.1 s) were among them. All were before the app's first line, so the sentence did
not depend on them.

Leader changes nobody caused: 2 in the release run (above; 1-minute load 8 to 11 in the 30 s samples around them,
with other runs compiling), 3 in the control run and 4 in the added-route run, all of the last 7 during the 30-minute waits
for the load and none during (4) or (5). The cause was not established.

Also observed, beside the criteria: 41 `GET` paths back to back gave the same status and code; bodies differ only
in `machine_id` of `/v3/info` and `next_page_token` of `/v3/events`, as before; 84 events read by cursor through the
link equal the direct read. Test pods are capped at 0.05 core: `vtick` was throttled in 224 of 614 periods (13.6 s),
`vbig` in 23 of 25.

### Harness

- After the release run, `cluster.sh down` stopped on Docker's "cannot remove container ... did not receive an exit
  event". The added-route run then found `nca-l2-*` objects, started no cluster (`probe.failed-start.run.log.gz`)
  and removed them. It was run once more, after the control. Nothing of the release run was lost or repeated.
- `C:` went from 48 GB free at the start of the runs to 30 GB at the end (other runs use the same disk), below the
  35 GB floor from about 13:54, while the added-route run was waiting for the load. It was left to finish and
  remove its cluster; it wrote logs only.

### Not covered

As in the first check.

Assets: `assets/VLINK-002/final/`. To run it again, from the clone's root in a script run with `bash -l`:

```bash
H=docs/testing/1.2.5/daemon/helpers/VLINK-002
~/nca127/bin/build 982a4fc9 ~/nca127/rel/f-l2/nca-probe $PWD/$H/probe.patch
~/nca127/bin/build 982a4fc9 ~/nca127/rel/f-l2/nca-control $PWD/$H/final/control.patch
bash $H/final/run.sh main ~/nca127/rel/nca-125-6b8e39dc
bash $H/final/run.sh probe ~/nca127/rel/f-l2/nca-probe
bash $H/final/run.sh control ~/nca127/rel/f-l2/nca-control
```
