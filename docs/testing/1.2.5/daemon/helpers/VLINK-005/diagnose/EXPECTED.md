# VLINK-005, scenario (4) once more: what is expected, fixed before the first dispatch

Record: `rubrics/cluster_link.csv`, VLINK-005. The first check ([../EXPECTED.md](../EXPECTED.md), on `8a44782f`)
saw "no request to the app failed" false in scenario (4). This runs scenario (4) only, once, to find out why.
Product: `release/1.2.5` at `0d32e205` (the product code of `3b5e15ad`; the link loop changed since `8a44782f`
with PR #634), release build made by the `record` workflow. Nothing below is changed after the first dispatch.

## Scenario (4), as in the first check

`setup` as in ../run.sh: 3 controllers (`m1` to `m3`) and 2 workers (`m4`, `m5`, `pool=app`, ingress) on one
GitHub-hosted runner, the fixture's firewall and website (answers every call at once), one link of scope `admin`,
`web` with one pod on each worker, a `GET /v3/apps` always waiting at the website, the app asked 10 times a second
through the ingress of `m4` from inside the cluster's network, timeout 2 s.

The website answers `500` for 120 s, then `401` for 120 s (`nca link list` on `m1` 5 s after each switch and every
10 s), then normally. Observed 15 s past the first `200` answer.

| Sentence | Holds when |
|---|---|
| "at most 35 s after it answers normally again" | the first `200` answer to the waiting `GET` arrives at most 35 s after the switch back |
| "`nca link list` named each reason" | every listing from 35 s after a switch shows the link `failing` with a reason that names it: `answered 500`; `refused this cluster's key (401)` |
| "the link has the same ID and scope" | the link afterwards has the ID and scope of the one before, and one key (one SHA-256) on every call since setup |
| "no request to the app failed" | every request of the client from 2 s before the switch to `500` to the end of the observation ends in `200` within 2 s |

## Baseline

On the same cluster, before the scenario: 240 s with the same client, the same waiting `GET`, the same listings
every 10 s, and no fault. Its failures are reported the same way. It decides no sentence.

## Readings

1. **The app's limits.** `~/nca127/briefs/RUNNER.md` says to give a pod 1 core for a traffic check; the task of
   this run says to keep the first check's app as it was. Kept: `reserved_cpu=0.05`, no `max_cpu` (so the hard cap
   is 0.05 core), 32 MiB reserved, 64 MiB maximum. The limits in the cgroups and the throttling counters are
   recorded once a second.
2. **"Which pod answered when the app says so."** Both pods answer `ok 1`, so the app does not say. The client
   adds the header `X-Req: <n>`, and a packet capture on `m4` and `m5` shows the pod each request was sent to.
3. **`nca pods`** is `nca app pods web` (there is no `nca pods`), with `nca cluster status` for the leader.

## What differs from the first check

- A GitHub-hosted `ubuntu-latest` runner (4 CPUs) in place of the laptop, with nothing else on it.
- The client is [client.py](client.py): the fixture's `requests` client with `X-Req`, the local port, the connect
  time and the failing step added.
- Recorded in addition: [sample.sh](sample.sh) on `m4` and `m5`, [watch.sh](watch.sh) on `m1`, `tcpdump` on `m4`
  and `m5` (ports 80, 8080, 2053), `docker events`, the proxy's and DNS container's logs, the five journals, the
  runner's load once a second.
- The wait for a 1-minute load below 8 before the baseline and before the scenario is at most 15 minutes, not 30
  (the check step has 45).
- No scenario other than (4) and no control: the control belongs to scenario (3).

## The rehearsal

`runner.sh rehearse` brings the same cluster up, runs a 45 s baseline and the code of scenario (4) with the website
answering normally throughout (two periods of 20 s). No fault is injected, so it is no run of the scenario. It is
there so that a fault of this harness is found before the one run. Any failed request in it is reported.
