# EDGE-002 on the commit that ships: a cluster of two machines uses both

First check of this record on 1.2.5 (2026-12-23). No rerun was made. The check is the committed one of
`docs/testing/1.2.2-backlog/` ([evidence](../../../1.2.2-backlog/evidence/EDGE-002.md)).

## Changes to the committed check, and readings

Fixed in `../../helpers/EDGE-002/final/EXPECTED.md` (commit `97812e56`) before the first run. Changed: the
cluster comes from the 1.2.5 fixture with `nca setup` and `nca join` (2 CPUs and 3 GB per machine, as
before), `run.sh` has the runner's paths, and the control patch was remade for the new
`scheduler/liveness.rs`. `check.py`, `lib.py` and `outage.py` ran unchanged.

Two readings matter:

- The record's control "leaves the second pod of the first app **pending** and fails". The product has no
  rule that puts the pods of an app on different machines, so a build that does not place on machine 2 puts
  both on machine 1. The control is judged on the placement check.
- Two committed checks expect the app's `version` to rise by one. It is the cluster revision of the deploy.
  They were run unchanged and were false again, for that reason.

## What ran

| | |
|---|---|
| Product | `release/1.2.5` at `982a4fc9` (branch `97812e56` differs under `docs/` only), release build made on the runner, `nca 1.2.5`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, the shipping binary's |
| Control | the same source with `helpers/EDGE-002/final/voters-only.patch`, debug build made on the runner, SHA-256 `a38e177778e680e12905361607b01a5bdd9db996db99effa12c192b0160fd6be` |
| Check run | <https://github.com/nabedra/container-apps/actions/runs/51311104563>: `check.py` and `outage.py` with a controller as machine 2, then `check.py` with a worker as machine 2 |
| Control run | <https://github.com/nabedra/container-apps/actions/runs/51311210640> |
| Runners | `ubuntu-latest`, Ubuntu 26.04.1, 4 CPUs, Docker 29.4.2; inner Docker 26.1.5. Check: Azure firmware. Control: AWS firmware |
| Results | `assets/EDGE-002/final/` |

Both workflow jobs show success because `runner.sh` exits 0; what held is in the lines below.

Commands:

    gh workflow run record.yml --ref final/EDGE-002 -f record=EDGE-002 -f ref=final/EDGE-002 \
      -f command='bash docs/testing/1.2.5/daemon/helpers/EDGE-002/final/runner.sh check "$RECORD_OUT"'
    # and the same with `runner.sh control`

Load: product run 10:45:44 load 1.39, 1.07, 0.59 to 10:51:16 load 0.31, 0.56, 0.51; worker run 10:51:39
load 0.86, 0.68, 0.55; control 10:48:28 load 2.26, 1.51, 0.84 to 10:49:22 load 1.16, 1.35, 0.82. The record
has no bound on load.

## Tester's reading, sentence by sentence

Product run, machine 2 a controller: 59 of 61 checks held. The two that did not are the `version` checks
above.

**"Live cluster of 2 VMs: deploy an app with `scale=2` and an app with `scale=4`: one pod of the first on
each VM and 2 of the second on each, all ready within 120 s."** Observed true, on two machine containers.
`a2` 1 and 1, `a4` 2 and 2, all ready 0.51 s after the deploy's answer (the check asks every 0.5 s; the
events show the last `pod.ready` 0.24 s after `app.created`). Earlier check: 4.4 s. Machine 1 was the only
voter and leader, machine 2 a `controller` and `learner`, both `active`, at the start and the end.

**"Through VM 2 deploy a change, redeploy with a different `scale`, set a secret and trigger a cron run:
each answers success,"** observed true, the cron run being a run of the job `manual`. 8 of 8 writes through
machine 2 (4 by its socket, 4 by its TLS port) answered 200 or 201, the slowest in 0.043 s (earlier 0.27 s).

**"a read through VM 2 right after shows it,"** observed true. The read of `a2` showed `V=2` and `V=3` (the
same lines are the two false `version` checks: 1 to 3 and 3 to 5, the revisions of the two deploys), `a4`
showed scale 6 and 2 and `desired_pods` 6 and 2, each secret showed version 1 and no value, and each run was
there on the first try.

**"and the same reads through VM 1 agree."** Observed true for every pair, the four lists (apps, jobs,
secrets, runs) and `cluster status`.

**"Negative control: a build that schedules only on voters leaves the second pod of the first app pending
and fails."** The control fails: observed true. 53 of 61 checks held (earlier 53 of 61). `a2` had both pods
on machine 1 and `a4` all four. **Pending: observed false.** Both pods of `a2` were `ready` on machine 1 and
no app had a pending pod, as in the earlier check. The product run holds both placement checks.

**"Evidence: commit hash, the exact commands, and the local run log."** Commit and commands above. The log
is that of the GitHub runs, not of a local run.

Of the specification:

- "every admin request sent to the second machine ... is answered as the voter would": observed true for
  the requests the check makes (the writes and reads above and the SDK's read of the pods). Not every route
  of the API was called.
- "writes relayed to the voter and visible to the next read through the same machine": observed true for
  the 8 writes.
- "Nothing in the cluster requires a third machine": observed true for what was looked at. At the end
  `quorum_available` true, 2 machines, 1 voter, no pending pod, and none of 62 events matches the check's
  words (capacity, quorum, pending, failed and so on). Both rolling updates had their new pods ready in
  10.4 and 10.6 s (earlier 25.6 and 28.6 s) and all runs succeeded.

## A worker as machine 2 (scheduling only)

P0 and the four P1 checks held: `a2` 1 and 1, `a4` 2 and 2, ready 0.51 s after the answer. The deploy was
sent 0.59 s after `nca join` returned. In the earlier check a deploy a few seconds after the join put all
pods on machine 1. `nca machines` showed a `LAST_SEEN` for the worker before this deploy (earlier `-`).

## Seen beside the criteria

- At the end of `check.py`, `a2` read `rolling_out` with 2 of 2 pods ready, the SDK listed 6 pods of `a4` (2
  wanted) and the events held 2 `pod.stopped` for 8 `pod.draining`. The last drains began less than 1 s
  before and the apps have a stop grace of 2 s; `outage.py`, seconds later, saw 3 pod containers on each
  machine, which is 2 of `a2` and 4 of `a4` as it then deployed them. The earlier check, whose steps were
  slower, read `ready`, 2 pods and 8 `pod.stopped`.
- Right after `nca join` returned, `nca machines` showed `-` under `RAFT` for the second controller;
  `check.py` read `learner` less than a second later.
- Both job runs ran on machine 1 (earlier both on machine 2). The record asks nothing about it.
- The daemons logged `pod interface guard incomplete; retried every pass` when a container was no longer
  there (4 times in the product run, 2 in the control).

## Outside the criteria: one machine stopped for 2 minutes (`outage.py`)

- Machine 1 (voter and leader) stopped, 134 s down: 3 of 3 writes and 3 of 3 reads through machine 2 got no
  answer in 8 s, and its 3 pod containers ran on. After the start, writes through machine 2 were accepted
  after 0.7 s, through machine 1 after 2.7 s, and all pods were ready after 2.7 s with the same IDs and
  placement (earlier 3.1 s, 5.2 s, 5.7 s).
- Machine 2 stopped, 121 s down: 24 of 24 writes and reads through machine 1 answered 200 (slowest 0.01 s).
  Its three pods were listed `ready` until 51 s after the stop; at 56 s their replacements were ready on
  machine 1. After the start the apps were ready within 2 s and the pods stayed on machine 1.

## Not covered

Two virtual machines (the machines are containers on one runner, one kernel); a scheduled cron occurrence;
that a worker serves no admin API; a second controller with `--ingress`; the CLI's writes through machine 2;
traffic to a pod; a load above the runner's own.
