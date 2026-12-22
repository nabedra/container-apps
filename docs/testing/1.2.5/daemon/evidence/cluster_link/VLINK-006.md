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
