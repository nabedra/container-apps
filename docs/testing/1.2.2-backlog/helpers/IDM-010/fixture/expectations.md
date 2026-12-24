# IDM-010 expectations for the repeating fixture (written before the counted runs)

The record asks for a simulated cluster with 5 machines and 50 seeds in which each report arrives 2 to 4 times, via
follower and leader. The first attempt used packet loss and reached that for 96 of 200 reports. This round the harness
repeats the reports itself.

## What the fixture is and what is the product

- Five Docker machines: m1, m2, m3 are the three voters; m4 and m5 join as workers, never vote and run all pods of
  part A.
- m4 and m5 run a build with `fixture.patch`. Its only change is in the send loop of `daemon/src/machine/status.rs`:
  after a voter has acknowledged a report that the product sent, the same report is sent again 1 to 3 times (2 to 4
  sends in all) with gaps of 100 to 1499 ms, as if the acknowledgement had been lost. Number, gaps and voters come from
  the seed. The first further send goes to the leader when the first went to a follower, else to a follower. A report
  that has had its sends is not queued again, so the 60 s resync adds no further send of it (part B tests the resync on
  the product). The next report waits until the sends are done, so no older report follows a newer one.
- The voters run the unmodified product of this branch. They decide what a repeated report changes. Their only
  difference from a default install is logging: `NCA_LOG=debug`, with only warnings, errors and the leader's line
  `committed a write another controller forwarded index=N` kept.
- Part B runs on the unmodified product on all five machines.
- Setting of part A on m4 and m5: `start_backoff_min` 15 s, so a killed pod is still failed while its report repeats.

## Part A, per seed (`analyse.py`)

A seed N is one app `idm10-sNN` of one pod, on m4 for odd N, on m5 for even N, four seeds at a time. The app is
deployed, the pod's container is killed with `docker kill`, and after the restart the app is removed. In seeds 5, 10,
..., 50 the leader's daemon is stopped once the fixture has begun to repeat the ready, failed or removal report (in
turn), until another voter names a new leader, and started again.

- A1 the three voters' raft logs hold the same status commands about the app.
- A2 a report is the run of commands with the same pod, generation, machine, allocation and status. The ready,
  failed, second ready and removal reports are there, and every report of the pod has 2 to 4 arrivals (log entries).
- A3 every report has an arrival through a follower (the entry's index is in a voter's forwarded line) and one through
  the leader (it is not).
- A4 on each voter the pod's events are exactly `pod.ready, pod.failed, pod.ready, pod.stopped`, and midway exactly
  `pod.ready` and `pod.ready, pod.failed, pod.ready`.
- A5 `apps.pods` through each voter every 0.3 s: over the whole seed `ready` is entered twice and `failed` once, the
  pod ends gone, and between a transition's repeats being done and the next action every sample is ready with the
  first generation.
- A6 each voter's allocation row (status, `changed_at`) is that of the last command that changed the committed status.
- A7 no allocation row is left after the removal and `pod.stopped` appeared once.

Part A holds only if all 50 seeds pass all of these and at least one leader change took place.

## Part B

resync_interval 5 s on all five machines through `/etc/nca/config.json`; one app of 5 pods; after all five are ready,
300 s in which nothing is deployed or asked but reads. 0 events of any type after the window's start on each voter,
`apps.pods` through each voter every 5 s unchanged, allocation rows unchanged, and at least 40 ready reports per pod
committed in the window.

## Negative control

The voters are built with `../record-every-report.patch` (`record_status` no longer ignores a repeat); everything else
is the same, the fixture on m4 and m5 included. It has to fail A4, A6 and B2.

## Changes to the first check, and why

The first check (`../lib.py`, `../run.py`, `../analyse.py`, `../up.sh`, `../run.sh`) stays as it was; the files of
this folder reuse `../lib.py` and the control patch `../record-every-report.patch`.

- Repeats come from the fixture build instead of a packet filter and a bpftrace probe: the filter reached 2 to 4
  arrivals for 96 of 200 reports only, which the record's "simulated cluster" allows to be done by the harness.
- "Via follower and leader" is read from the voters (the leader's line for a forwarded write, with the entry's index)
  instead of the machine's posts.
- m4 and m5 are workers, not standby controllers, so that the fixture build can never become a voter.
- `apps.pods` is read through each of the three voters, not one.
- The wait for "ready again" first waits for `pod.failed` (the first check's wait could return on the old state).
- Ten seeds stop the leader's daemon; the first check never changed the leader.
- `propose_timeout` stays at its default; `start_backoff_min` is 15 s, not 20 s.
- Every status report the pod sends is judged, `Starting` included, not only ready, failed and removal.

## Counted runs

One dispatch of `record.yml` for the product and one for the control. Runs with a few seeds and a 40 s window first try the
harness and are not counted: seeds 1, 2, 5, then, after the fixture was changed to ask a voter for the leader (the
machine's held view named an old one after a change of leader), seeds 1, 5, 10, 15.

## The sampler, changed for the second attempt (written before the second counted run)

In the first counted run `apps.pods` did not hold in 4 of 50 seeds. In each, one request of the sampler to the voter
whose daemon was being stopped hung for about 8 s, and its answer was filed under the time the request was sent. Only
the reading of `apps.pods` changes. Fixture build, control patch, seeds, part B's window and every other check are as
they were.

| Change | Reason |
|---|---|
| A request of the sampler is sent once and waits at most 1 s (`run.py` `Reader`: the SDK's own further attempts are off). One without an answer is counted and asked again (part A after 0.3 s, part B up to 5 times). | A request that hangs shows nothing about the pod at a known time. |
| A reading is (sent, answered, view). It counts for a quiet window only when both lie inside, with the same 0.3 s margins. | The answer shows the pod at some moment between the two. |
| Each stop of a voter's daemon is written down (when it was stopped, when its start was asked for). From the voter's last answer before the start to its first request after it, its states are the ones read through another voter; each of the other two, in turn, has to give the same result: ready, failed, ready, gone, generation 1. | While a daemon is down there is nothing to read through it. |
| The first answer after that has to show a state and generation that each other voter showed in its readings around that time, and the voter's own answers never hold more than two ready and one failed stretch. | The stopped voter still has to be right once it answers, and never show a transition twice. |
| A seed's samplers are stopped only once every stopped voter has answered again (at most 90 s). | Otherwise "once it answers again" is not observed. |
| Part B reads with the same 1 s limit. | The same requests. |
| Shake-out only: seeds 9, 5, 10, 15 (seed 9 was one of the four, the others change the leader while it runs), and `run.py PROBE`: a voter's daemon is halted with SIGSTOP, the request has to be given up after 1 s and answered after SIGCONT. | Shows the limit working without waiting for chance. |

A voter that was never stopped is judged on its own answers, exactly as before.
