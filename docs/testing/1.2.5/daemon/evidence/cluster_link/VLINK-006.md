# VLINK-006: a change is made at most once, and never late

2026-12-22. Product: commit `8a44782f`, its library compiled into the harness (test profile, feature
`integration-faults`, no fault switched on). The release binary was not run. Readings of the texts, set-up
and expectations: `../../helpers/VLINK-006/EXPECTED.md`, committed before the first run.

## What ran

| | Check | Negative control (`control.patch`) |
|---|---|---|
| Harness binary SHA-256 | `794bf3fa65c03728fdbb303994e187d8ac42069fc5dd8e6eb84131776674ae29` | `23f53ec3b4c12793c582fc11fa102bea6f2da9e108b92f692b24ca877c844539` |
| Run, UTC | 16:35:21 to 16:38:01 | 16:07:57 to 16:10:41 |
| Load (1, 5, 15 min), start / end | 28.63 31.21 30.61 / 18.12 26.13 28.85 | 25.21 24.85 25.31 / 27.50 26.97 26.13 |
| Exit | seed 1: 101; seeds 2 to 10: 0 | seeds 1 to 10: 101 |

Release binary of the same product code (`git diff 5b6b96b6 8a44782f -- daemon sdk scripts aws-handler` is
empty), for reference only: SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`,
`nca version` prints `nca 1.2.5 (admin API v3)`.

## Against `pass_criteria`

| Sentence | Observed |
|---|---|
| 3 controllers, test website over real connections, 10 seeds in parallel | true. Website answers at once in seeds 1 to 5, holds the calls in 6 to 10 |
| 200 writes per seed, each given until answered | true. 140 deploys and 60 job runs per seed; 2000 of 2000 answered |
| 20 cuts per seed at the three points, and the leader stopped once | true. 7 before the cluster got the requests, 7 between commit and answer (4 answer never arrived, 3 arrived unacknowledged), 6 in the middle of the website's answer. The leader was stopped in 10 of 10 seeds and another node led. In all 10 the 5 changes of that wave were already committed |
| each request made exactly one change | true, 10 of 10. 1400 history entries and revision +1400 for 1400 deploys, 600 runs for 600 run requests. The same after all 2000 were given once more |
| every answer matches its change | true. 0 of 2000 do not |
| each cut point hit at least once | true, 10 of 10 |
| 20 deploys whose time has passed: `503`, none committed | true. 200 of 200 answered `503`, code `unavailable`, "the time in which this request could start (`before`) had passed: it was not carried out"; 0 committed, revision unchanged |
| the same with the cluster 10 minutes behind | true. 200 of 200; 0 committed |
| a deploy with 30 s left is carried out | true, 10 of 10: `200`, one history entry, revision +1 |
| negative control makes some change twice and fails | true. See below |

The specification's "the repeat returns the first result": true. 0 of 2000 second answers differ from the
first; the 4090 answer copies the website received, lost ones included, are equal per request. The first
write, given again after its `before`, got `200` and its first body in 10 of 10.

## Beside the pass criteria (seed 1)

- **Observed true:** website stopped, a deploy queued with 5 s left, a newer deploy made directly, website
  back after 10 s: the old one is answered `503`, the app keeps the newer value.
- **Observed false:** the answer that carries a deploy with 5 s left is made at once and sent 20 s later, a
  newer deploy is made directly meanwhile. The answer left the website 16864 ms after `before`. The request
  was answered `200`, `"action":"updated"`, and the app's env is `{"V":"l-old"}`: the newer `l-new` was
  undone. (In the control run: 16941 ms, the same.)

The cause: the cluster counts `before - now` from the arrival of the answer
(`daemon/src/link/request.rs:90` and `:148`; arrival is `daemon/src/webhooks/mod.rs:351`, when the response
head is there; checked at `request.rs:292`). Time the answer spends on its way is added to the bound. A call
has 40 s (`daemon/src/link/mod.rs:39`), which limits it. `docs/api/v3.md` and the plan say "counted from
the arrival of the answer"; the record says the time is read against the platform's clock and that a waiting
deploy "can therefore never undo a newer one".

## Negative control

The build that ignores the ID, same harness, seeds 1 to 10. Before anything was given again: 10 job runs ran
twice (seeds 3 to 10) and 30 deploys were answered `"action":"unchanged"` (seeds 1 to 10, carried out
again). After all were given again: 1990 of 2000 requests had made more than one change (2790 history
entries for 1400 deploys, 1210 runs for 600), and 2000 of 2000 second answers differ. The deploys whose time
had passed were refused as in the check (that part does not depend on the ID).

## Harness faults and the second run

- Two, found by one smoke run (seed 1, 40 writes, not counted) and fixed before any counted run: see
  `EXPECTED.md`.
- The run started at 16:07:57, meant as the check, ran the control's binary: the two scratch trees share
  relative paths and the target directory, and cargo compares only file times. Its binary has the control
  build's SHA-256 and the library holds paths of the control's tree only
  (`assets/VLINK-006/control/provenance.txt`). `run.sh` now rebuilds from the tree under test and refuses a
  library of another tree. The check was then run once. The 16:07:57 run is the control run above; the
  control was not run again.

## Not covered

- The release binary; a shifted clock (the website's was put 10 minutes ahead instead).
- A leader stopped before its requests were committed (seeds 2, 4, 6, 8, 10 aimed at it and did not hit it).
- The cluster's own answer cut while it is sent.
- Writes other than deploy and job run, among them the three that keep no receipt (webhook test, usage
  webhook test, metrics).
- Many repeats of one request (about two copies of each here), a repeat after the receipt expired, all
  controllers restarted.

## Run again

```sh
H=docs/testing/1.2.5/daemon/helpers/VLINK-006
bash $H/run.sh /tmp/vlink006-check
bash $H/run.sh /tmp/vlink006-control $H/control.patch
```

It needs `~/nca127/bin/cg` and `~/nca127/bin/quiet`. Raw results: `assets/VLINK-006/`.

## Second check

2026-12-22, after the fix round of PR #634. Product: `release/1.2.5` at `3b5e15ad`, its library compiled into the
harness (test profile, feature `integration-faults`, no fault switched on), as the record names an in-process
cluster. Host: GitHub-hosted `ubuntu-latest` runners, 4 CPUs, 16 GB, kernel 7.0.0-1024-azure, rustc 1.94.1. All 10
seeds ran in parallel there. Scripts, readings and expectations: `../../helpers/VLINK-006/second/`
(`EXPECTED.md`, committed before the first dispatch). Both runs built `5011be7b`, which differs from `3b5e15ad` in
that folder only (printed by each run). One run of each; nothing was rerun.

| | Check | Negative control (`second/control.patch`) |
|---|---|---|
| Run | [51173839488](https://github.com/nabedra/container-apps/actions/runs/51173839488) | [51177658796](https://github.com/nabedra/container-apps/actions/runs/51177658796) |
| Harness binary SHA-256 | `3900ac5d6d6352663d791074e5f1519184c8a2c6ec0b4e9a791d794662e1bd0d` | `6ff1cc0c7b025b017ac3524fb95ef9fca841132948255641f2302f629ae43277` |
| Seeds, UTC, runner uptime and load (1, 5, 15 min) | 21:40:29 (up 15 min, 5.58 4.81 2.94) to 21:43:55 (up 18 min, 1.28 3.76 2.96) | 21:56:40 (up 12 min, 5.13 4.54 2.63) to 21:58:51 (up 15 min, 10.13 8.13 4.31) |
| Exit | seeds 1 to 10: 0 | seeds 1 to 10: 101 |

Release binary the workflow built from the same commit, for reference only (the harness does not run it):
SHA-256 `fb2e65d7a559de5a4eedb6d2aed54bf5554d7df34824832b9f8ba24e2c8ff361`, `nca 1.2.5`.

### Tester's reading, against `pass_criteria`

All in run 51173839488 except the last row.

| Sentence | Observed |
|---|---|
| 3 controllers, test website over real connections, 10 seeds in parallel | true. Website answers at once in seeds 1 to 5, holds the calls in 6 to 10. No leader change that nobody caused |
| 200 writes per seed, each given until answered | true. 140 deploys and 60 job runs per seed; 2000 of 2000 answered |
| 20 cuts per seed at the three points, and the leader stopped once | true. In each seed 7 before the cluster got the requests, 7 between commit and answer (4 answer never arrived, 3 arrived unacknowledged), 6 in the middle of the website's answer. The leader was stopped in 10 of 10 and another node led. In all 10 the 5 changes of that wave were already committed |
| each request made exactly one change | true, 10 of 10. 1400 history entries and revision +1400 for 1400 deploys, 600 runs for 600 run requests. The same after all 2000 were given once more |
| every answer matches its change | true. 0 of 2000 do not |
| each cut point hit at least once | true, 10 of 10 |
| 20 deploys whose time has passed: `503`, none committed | true. 200 of 200 answered `503`; 0 committed, revision 144 before and after in each seed |
| the same with the cluster 10 minutes behind | true. 200 of 200; 0 committed, revision unchanged |
| a deploy with 30 s left is carried out | true, 10 of 10: `200`, one history entry, revision 144 to 145 |
| negative control makes some change twice and fails | true, run 51177658796. See below |

The text each of the 400 expired deploys got (200 per part) was the same, `503`, code `unavailable`:

> the time in which this request could start (`before`) had passed: it was not carried out

The other text ("may have passed") was given to none of them. Each text is in `refusals` of
`seed-*/summary.json`.

The specification's "the repeat returns the first result": true. 0 of 2000 second answers differ from the first;
the 4087 answer copies the website received, lost ones included, are equal per request. The first write, given
again after its `before`, got `200` and its first body in 10 of 10.

### Beside the pass criteria (seed 1 of run 51173839488, once each)

| Try | Observed |
|---|---|
| Website stopped, a deploy queued with 5 s left, a newer one made directly, website back after 10 s | true: `503` "had passed"; the app keeps the newer value |
| (a) 5 s left, the website holds the answer 20 s after it wrote `now`, a newer deploy meanwhile | true: the answer left 16876 ms after `before`; `503` "had passed"; 0 history entries with its value, revision +1 (the newer one), the app has the newer value. 3124 ms were left at `now` (the request waited for the next call) |
| (b) 30 s left, held 20 s | true: `200`, one history entry, revision +1. The answer left 8106 ms before `before` |
| (c) as (a), in the answer to the first call of a new leader | true: the answer left 15001 ms after `before`; `503` (text below); 0 history entries, revision +1, the app has the newer value |

The text of (c):

> the time in which this request could start (`before`) may have passed: it was not carried out. The website's clock is only known to within 22 s here, because its answers take long; give a request more time than that

That each try happened as meant: the website gave each request once, in the held answer, held it 20000 to 20001 ms
after `now`, and the cluster did not close the call early. In (c) node 2 was stopped (9 ms), node 0 led, no call
reached the website between the stop and the held one, and that call had `wait` 0 and an empty `running`, as the
first call of a term has; the website had kept it 66 ms at its gate until the request was queued.

The first check's finding (a request held up in transit carried out after its time, `200`) was not seen: (a) is that
case.

### Negative control

The build that ignores the ID, same harness, seeds 1 to 10, without the tries beside the pass criteria. Before
anything was given again: 10 job runs ran twice (seeds 3 to 10) and 30 deploys were answered `"action":"unchanged"`
(seeds 1 to 10, carried out again). After all were given again: 1990 of 2000 requests had made more than one change
(2790 history entries for 1400 deploys, 1210 runs for 600), and 2000 of 2000 second answers differ. The deploys
whose time had passed were refused as in the check (that part does not depend on the ID).

### Not covered

- The release binary; a shifted clock (the website's was put 10 minutes ahead instead).
- A leader stopped before its requests were committed (seeds 2, 4, 6, 8, 10 aimed at it and did not hit it).
- The cluster's own answer cut while it is sent. Writes other than deploy and job run.
- Many repeats of one request (about two copies of each here), a repeat after the receipt expired, all controllers
  restarted.
- A website whose clock is **set** forward, with a slow first answer after it. From reading
  `daemon/src/link/clock.rs:76-93` (not tried): such an answer's range still overlaps what was known, so the older,
  lower bound stays for it, and a request in it could start late by at most the time that answer travelled. The
  implementer's note says the same. A clock set by 10 minutes, as here, is seen at once.
- The second try of a write whose `before` passes between tries, and a machine that was suspended.

### Run again

```sh
H=docs/testing/1.2.5/daemon/helpers/VLINK-006/second
gh workflow run record.yml --ref check/VLINK-006-second -f record=VLINK-006 -f ref=check/VLINK-006-second \
  -f command="bash $H/run.sh \"\$RECORD_OUT\""
# the control: the same with  "bash $H/run.sh \"\$RECORD_OUT\" $H/control.patch"
```

Raw results: `assets/VLINK-006/second/`.

## On the commit that ships

2026-12-23. Product: `release/1.2.5` at `982a4fc9`, its library compiled into the harness (test profile, feature
`integration-faults`, no fault switched on), as the record names an in-process cluster. The second check's scripts,
none changed; the only difference is `REF=982a4fc91a42772c5fa132d4d274b8cabb553455` in the dispatch command.
Expectations: `../../helpers/VLINK-006/final/EXPECTED.md`, committed (`43365a02`) before the dispatches. Host:
GitHub-hosted `ubuntu-latest` runners, 4 CPUs, 16 GB, kernel 7.0.0-1024-azure, rustc 1.94.1. All 10 seeds ran in
parallel. One run of each; nothing was rerun.

| | Check | Negative control (`second/control.patch`) |
|---|---|---|
| Run | [51274467590](https://github.com/nabedra/container-apps/actions/runs/51274467590) | [51274517099](https://github.com/nabedra/container-apps/actions/runs/51274517099) |
| Harness binary SHA-256 | `e36baabd78e12b64ea870d9dd30e874f7422c7058341f4f13b5e3f33d2094b0a` | `6a9bfd3e3e304343972f98d81753b73db2d45e2a6b02df4d84dce797198b4b15` |
| Seeds, UTC, load (1, 5, 15 min) start / end | 07:36:37 to 07:40:04, 5.79 4.55 2.54 / 1.37 3.99 2.82 | 07:40:48 to 07:42:53, 5.17 4.59 2.83 / 7.61 5.81 3.50 |
| Exit | seeds 1 to 10: 0 | seeds 1 to 10: 101 |

Release binary the workflow built in both runs (the harness does not run it): SHA-256
`93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, `nca 1.2.5`, the shipping binary's.

### Tester's reading, against `pass_criteria`

All in run 51274467590 except the last row.

| Sentence | Observed |
|---|---|
| 3 controllers, test website over real connections, 10 seeds in parallel | true. Website answers at once in seeds 1 to 5, holds the calls in 6 to 10. No leader change that nobody caused |
| 200 writes per seed, each given until answered | true. 140 deploys and 60 job runs per seed; 2000 of 2000 answered |
| 20 cuts per seed at the three points, and the leader stopped once | true. In each seed 7 before the cluster got the requests, 7 between commit and answer (4 answer never arrived, 3 arrived unacknowledged), 6 in the middle of the website's answer. The leader was stopped in 10 of 10 and another node led. In all 10 the 5 changes of that wave were already committed |
| each request made exactly one change | true, 10 of 10. 1400 history entries and revision +1400 for 1400 deploys, 600 runs for 600 run requests. The same after all 2000 were given once more (no id was carried by more than 3 calls) |
| every answer matches its change | true. 0 of 2000 do not |
| each cut point hit at least once | true, 10 of 10 |
| 20 deploys whose time has passed: `503`, none committed | true. 200 of 200 answered `503`; 0 committed, revision 144 before and after in each seed shown |
| the same with the cluster 10 minutes behind | true. 200 of 200; 0 committed, revision unchanged |
| a deploy with 30 s left is carried out | true, 10 of 10: `200`, one history entry, revision +1 |
| negative control makes some change twice and fails | true, run 51274517099. See below |

The text each of the 400 expired deploys got, `503`, code `unavailable`:

> the time in which this request could start (`before`) had passed: it was not carried out

None got the "may have passed" text. The specification's "the repeat returns the first result": true. 0 of 2000
second answers differ from the first; the 4089 answer copies the website received, lost ones included, are equal per
request. The first write, given again after its `before`, got `200` and its first body in 10 of 10.

### Beside the pass criteria (seed 1 of run 51274467590, once each; seconds after the seed's start at 07:36:37)

| Try | Observed |
|---|---|
| Website stopped, a deploy queued with 5 s left, a newer one made directly, website back after 10 s (ended t+138.8) | true: `503` "had passed"; the app keeps the newer value |
| (a) 5 s left, the website holds the answer 20 s after it wrote `now`, a newer deploy meanwhile (t+160.9) | true: the answer left 16968 ms after `before`; `503` "had passed"; 0 history entries with its value, revision +1 (the newer one), the app has the newer value. 3032 ms were left at `now` |
| (b) 30 s left, held 20 s (t+182.9) | true: `200`, one history entry, revision +1. The answer left 8094 ms before `before` |
| (c) as (a), in the answer to the first call of a new leader (t+206.4) | true: the answer left 15001 ms after `before`; `503` (text below); 0 history entries, revision +1, the app has the newer value |

The text of (c):

> the time in which this request could start (`before`) may have passed: it was not carried out. The website's clock is only known to within 22 s here, because its answers take long; give a request more time than that

In each try the website gave the request once, in the held answer, held it 20000 to 20001 ms after `now`, and the
cluster did not close the call early. In (c) node 2 was stopped (12 ms), node 0 led, no call reached the website
between the stop and the held one, and that call had `wait` 0 and an empty `running`.

### Negative control (run 51274517099)

`control.patch` applies to `982a4fc9` with line offsets (`patch.log`). Before anything was given again: 10 job runs
ran twice (seeds 3 to 10) and 30 deploys were answered `"action":"unchanged"` (seeds 1 to 10, carried out again).
After all were given again: 1990 of 2000 requests had made more than one change (2791 history entries for 1400
deploys, 1210 runs for 600), and 2000 of 2000 second answers differ. The deploys whose time had passed were refused
as in the check (that part does not depend on the ID).

### Seen in the logs, no observation affected

- 148 warnings `cannot bind the wake listener; retrying addr=127.0.0.1:2054`: the test nodes share one host and
  loopback (146 in the second check).
- 58 errors `openraft ... GetLinearizer ... error: raft stopped`, in seeds 6 and 8 only, written after the harness
  stopped the leader (node 0) inside its process. The second check's logs have none. The lines do not name the
  caller; the cause was not looked into.

### Not covered

- The release binary and its build profile (`lto = "fat"`); real Docker, pod network and Caddy (fakes).
- A shifted clock (the website's was put 10 minutes ahead instead); a suspended machine.
- A leader stopped before its requests were committed (seeds 2, 4, 6, 8, 10 aimed at it and did not hit it).
- The cluster's own answer cut while it is sent. Writes other than deploy and job run.
- Many repeats of one request, a repeat after the receipt expired, all controllers restarted.
- A website whose clock is **set** forward, with a slow first answer after it (`daemon/src/link/clock.rs:80`, read in
  the code by the second check, not tried; `daemon/src/link` is unchanged since).

### Run again

```sh
H=docs/testing/1.2.5/daemon/helpers/VLINK-006/second
F=982a4fc91a42772c5fa132d4d274b8cabb553455
gh workflow run record.yml --ref final/VLINK-006 -f record=VLINK-006 -f ref=final/VLINK-006 \
  -f command="REF=$F bash $H/run.sh \"\$RECORD_OUT\""
# the control: the same with  "REF=$F bash $H/run.sh \"\$RECORD_OUT\" $H/control.patch"
```

Raw results: `assets/VLINK-006/final/`.
