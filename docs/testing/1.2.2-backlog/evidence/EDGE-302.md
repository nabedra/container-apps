# EDGE-302 Drain refuses machines holding local persistent volumes and is undone when unsafe

Product binary `nca-be1fcf99` (`nca 1.2.3`, release build), sha256
`9edad2e88306903ac1a5c7fd038761c304c21291d47095cef587bfa64e595271`, on every machine (checked in each `up.log`).
Check, expectations and SDK from commit `608b8489` of this branch; `daemon/src` and `sdk/python/src` there are
those of `be1fcf99`. Source lines below are quoted from that tree. Check: `helpers/EDGE-302/`
(`expectations.md`, `check.py`, `up.sh`, `run.sh`). Raw data: `assets/EDGE-302/`.

## Where it ran

On the laptop, on Docker machines (systemd containers with their own inner Docker, 2 CPUs and 3 GB each, host
Docker 29.1.3, Python 3.14.4 on the WSL host, subnet 172.31.238). The record judges bounds in time (5 s, 120 s), so
it was not sent to a runner. One counted run, 08:37 to 09:11 UTC on 2026-12-22: 34 of 34 checks pass, no case
stopped by an error, no `503` without a leader on a raw call (the SDK's own retries are not counted).

| Part | Cluster | 1-minute load at start and end | Highest load seen |
|---|---|---|---|
| live (3 machines) | 3 controllers | 7.76, 16.41 | 16.41 |
| main (cases a, c, e, d, b and f, seeds) | controllers m1, m2, m4, worker m3 | 6.88, 7.62 | 22.66 |

Each part began below a load of 8; other work on the laptop raised it afterwards.

## Readings

As fixed in `expectations.md` before the run. A local persistent volume is `Volume(type="local")`. "Remove the app
with retain=True" is a volume declared `retain=True` and `apps.remove`. "A pod with an external disk" is
`type="persistent"` answered by the check's volume handler (loop devices, a job on `volume.*` with
`infrastructure=True`). `nca machine leave ID` is `nca machine leave` on that machine. The record's in-process
4-machine cluster with a fake runtime was run on the live cluster with its 3 controllers, and the start and stop
counters are Docker's event stream of every machine. A = m2, C = m4 and E = m1 are voters; B and D are the worker
m3. Zones come from a fake metadata service: m1 and m3 in `e302-a`, m2 and m4 in `e302-b`.

## Pass criteria, sentence by sentence

**(a) "drain(A) raises within 5 s, A is active, container ids unchanged."** `ConflictError` after 0.010 s, naming
app `a-db` and volume `data`. A read `active` in all 150 readings (every 100 ms) from the call to 15 s after it.
The 3 containers on A kept their ids, no `die` event, no pod pending in 70 readings, no event written by the call.

**(a) "Remove the app with retain=True ... drain(A) is still refused."** With only the volume left on A (row
`retained`, machine m2, no pod of the app): `ConflictError` after 0.007 s naming `a-db` and `data`, A `active` in
every reading. Also run, for the specification's leave sentence: `nca machine leave` on A in that state exited 1
after 0.116 s naming both, A stayed `active`.

**(b) "drain completes, its pods are ready elsewhere, B accepts no new pods", "within 120 s".** `drain(B)` returned
after 51.3 s (load 14.4). The 4 pods of `b-slow` (2), `b-one` and `b-proc` were ready elsewhere, B's pod list was
empty, B `draining`.

**(b) "the ready count of every app, sampled every 100 ms, never falls below desired".** `ready_pods` of the four
apps, 492 to 494 samples each over the drain: none below `desired_pods` (minima 2, 1, 1, 2 for desired 2, 1, 1,
2). The median and 99th percentile interval was 0.10 s; each app has one interval over 0.2 s, of 1.96 s (the same
moment for all four), which is not covered by a sample.

**(b) "no pod is placed on B during or after the drain".** No `pod.scheduled` named B and no workload container was
created on B from the call on. A 3-pod app deployed during the drain and a 4-pod app deployed after it were ready
on other machines; an app whose label only B has, deployed after the drain, was still `pending` 20 s later with B
still `draining`. See "Seen in the shake-out" for the same app deployed during the drain.

**(c) "drain with timeout 30 s raises, C returns to active within 5 s".** `ConflictError` after 0.006 s
(`evacuation is unsafe: pod main-0 has no room on any other machine`). The call was refused at once: C never read
anything but `active`, so the 30 s timeout played no part. An evacuation that turns unsafe while the drain runs is
in the `midway` seeds.

**(c) "a new pod can be placed on C, unmoved pods never stopped".** A new pod with a label only C has was ready on C
after 4.1 s. The 4 containers on C (2 that fit nowhere else, 2 that do) kept their ids, no `die` event.

**(d) "events in order pod stopped, unmounted, volume.detach, then the pod running in the same zone on another
machine".** The drain returned after 4.3 s; D `draining`, pod list empty. Seconds after the call on the host clock:
the old container's `die` 2.28, the device gone from D's mount table 2.33, the `detach` request at the handler 2.98
(device found not mounted), the new container's `start` 6.95 on m1, ready seen at 8.43. In the event log
`pod.stopped` (id 97) precedes `volume.detach` (100), `volume.attach` (101) and `pod.started` (103). The committed
`pod.stopped` comes after the unmount (the machine confirms the removal once the disk is unmounted); the container
stop comes before it. The volume's zone, D's and m1's are all `e302-a`; m2 and m4 (`e302-b`) took nothing.

**"Repeating drain on B changes nothing."** On the drained B, 3 SDK drains in a row and 5 at once (overlapping) all
returned without error, the longest in 0.015 s. Machines (without `last_seen`), pods of all 6 apps (without
`cpu_usage` and `memory_usage`), containers, the drain read and the revision were equal before and after and no
event was added. In the stored state of each of the three controllers the tables `machine`, `drain_episode` and
`allocation*` (58 rows) were equal.

**(e) "the drain raises at the timeout and the machine is `active`".** `e-never` has a server only in a container
started before a cut-off, so its copy on another machine (m2) never became ready. `drain(E, timeout="30s")` raised
`WaitTimeoutError` after 31.4 s; E read `active` 0.005 s after the raise, 1.45 s after the deadline, having read
`draining` during the drain. The original container kept its id with no `die` event, `ready_pods` stayed 1 in 296
samples (one interval of 1.9 s), a new pod with a label only E has was ready on E, and the never-ready copy was
gone.

**(f) "3 repeated and 5 concurrent drains on a draining machine have one effect".** While `drain(B)` was
`running`: 3 raw `POST :drain` in a row and 5 at once (all sent within 0.9 ms, before the first answer), through the
three controllers, each `202 running` with the first call's `deadline`. One effect: one `pod.scheduled` per pod that
was on B (2, 1, 1), 4 `pod.stopped` for the 4 old pods, one `machine.drained`. Together with the 8 calls on the
drained B above.

**"20 seeds of random machine and pod counts: no seed ends with a machine `draining` after a failed call."** 20 of
20 seeds ran (`assets/EDGE-302/seeds.tsv`, `main/seeds.json.gz`). 16 calls failed (4 refused up front as unsafe, 4
refused for a local volume, 4 timed out, 4 turned unsafe after the labels of the other machines were taken away);
after each the drained machine read `active` (at most 0.029 s after the raise), no machine read `draining` 6 s
later, and the containers on the drained machine kept their ids. In the 8 timeout and midway seeds the machine had
read `draining` before it returned. 4 calls succeeded (m3 only; the machine was then removed and joined again).
Machines that could hold the pods: 1 to 4; pods: 1 to 6; drained: m1 3, m2 2, m3 10, m4 5 times.

**(a, live) "`machines.drain` and then `nca machine leave` on machine 2 ... are both refused in under 5 s with an
error naming the app and the volume".** `drain` raised `ConflictError` after 0.020 s; `nca machine leave` exited 1
after 0.121 s (load 7.0 at both). Both name app `l-db` and volume `data (v-2ff7b4f1f5f4656e)`.

**(a, live) "machine 2 stays `active` and listed; for 120 s every pod on it keeps its container id, the stateful pod
keeps its file's SHA-256 and no pod of the app is pending."** 111 readings over 120.4 s: m2 listed and `active` (also
in 1220 readings at 100 ms from the drain on); the 3 container ids equal in every reading, no `die` event; 23
readings of the 1 MiB file all `dd13844e86e3f66cb9a1cbd13804d78ca50704617f106348de3b6cb66135bc75`; 3 pods listed,
none pending, in every reading. The event log has nothing after the two refusals.

**Evidence asked for (commit hash, event log, container ids before and after, run log).** Commit above;
`*/events.json.gz`; container ids in `*/results.json.gz` (`containers_before`, `containers_after`) and
`*/docker-events-*.jsonl.gz`; `*/check.log.gz`, `*/up.log`, `*/env.txt`.

## Negative controls

Both run after the counted run, once each, same check, mutants built from `be1fcf99` (debug builds).

**"A build that drains A anyway must fail (a)."** `drain-anyway.patch` (no drain refusal for local volumes, no
drain unsafe; the leave refusal is untouched), sha256 `5f28d983449298a5...`. Case a: 7 of 8 checks fail.
`drain(A)` returned without error after 30.3 s; A read `draining`; 3 `die` events on A; a pod was pending in 88 of
125 readings; the second drain returned in 0.009 s. `a6` (the volume is retained) passes.

**"A build that leaves the machine `draining` after a timeout fails (e)."** `stuck-after-timeout.patch`, sha256
`9d0a9fdc08d14c05...`. Case e: `e2` fails ("now draining; states from the call on ['draining']"; the large negative
numbers on that line are the check printing a time that never came), `e4` fails (no pod can be placed on E) and
`e6` fails (the copy on m2 stays). `e1`, `e3` and `e5` pass: the call still raises `WaitTimeoutError`.

## Shake-out, reruns and faults of the check

No counted part and no control was run twice. Before them the check was shaken out uncounted on the same kind of
cluster (seeds 100 to 104, a 20 s watch, no waiting for load). That found, and these were changed before commit
`608b8489`:

- the check read the pods of a removed app and took the `404` for a failure (a6);
- it asked for the new disk pod to be ready at the moment the drain returned (d4); it now waits for it;
- it compared the live `cpu_usage` and `memory_usage` of pods as state (f4);
- it deployed the app that only B can take during the drain of B (next section); that app is now deployed after it.

The first 4-machine shake-out was also cut off by the time limit of the shell that ran it, during case b and f and
before the seeds. Its cluster was removed, and cases a, d, b and f and the seeds were run again, still uncounted
(c and e had passed). The f4 comparison was changed after that second run and checked on its stored data.

## Seen in the shake-out

A pod deployed during a drain that fits only on the draining machine ends the drain:
`draining machine ... failed: evacuation is unsafe: pod main-0 is waiting for room that only this machine has`; the
machine returns to `active` and the new pod is placed on it (`daemon/src/state/drain.rs:443`, a stated rule).
`assets/EDGE-302/shake-out-pod-waiting-for-the-draining-machine.txt`.

## Other things seen

- `machine.drained` is committed before the external disk is detached: in (d) it has id 98, with `pod.stopped`,
  and `volume.detach` has id 100. The receipt in `daemon/src/state/cell_events.rs:139` emits it once no allocation
  is left, without looking for an attached disk; `finish_drain` then emits none. `docs/api/v2.md` section 11 calls a
  drain completed only when every external volume is detached (the drain's own state and the SDK call did wait).
- A disk pod is stopped before its copy starts, so its app is `degraded` during the drain (event `app.degraded` in
  (d)), and the SDK's `drain` returned (4.3 s) before the copy started (6.95 s). The record's specification says
  both that the ready count of every app never falls below desired during a drain and that such a pod is stopped,
  detached and restarted; (b), where the pass criteria ask for the count, has no disks.
- The refusal reads "the local persistent volume volume \"data (v-...)\"" (the word twice,
  `daemon/src/state/drain.rs:195` and `:210`).
- The unsafe refusal names the pod `main-0` without its app (`daemon/src/state/drain.rs:439`).

## Not covered

No in-process cluster, fake runtime or simulated schedule: a seed chooses a layout, a kind of call and timings on
one live cluster, and the "machine count" is the number of machines that may hold its pods, not the size of the
cluster. No real disk handler and no data carried between machines. A successful drain was made only of the worker.
`nca machine remove` without force and a drain by an infrastructure key were not run. The retained-volume refusal
was run in the 4-machine cluster only. The load was above 8 for much of the run; every bound held.

## Rerun

    export LIVE_PREFIX=nca-bl-edge302 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t4
    bash docs/testing/1.2.2-backlog/helpers/EDGE-302/run.sh OUT_DIR both
    ~/nca123/bin/mutant $PWD/docs/testing/1.2.2-backlog/helpers/EDGE-302/drain-anyway.patch ~/nca123/rel/mut-EDGE-302 be1fcf99
    ~/nca123/bin/mutant $PWD/docs/testing/1.2.2-backlog/helpers/EDGE-302/stuck-after-timeout.patch ~/nca123/rel/mut-EDGE-302-stuck be1fcf99
    NCA_BIN=~/nca123/rel/mut-EDGE-302 bash docs/testing/1.2.2-backlog/helpers/EDGE-302/run.sh OUT_DIR control-a
    NCA_BIN=~/nca123/rel/mut-EDGE-302-stuck bash docs/testing/1.2.2-backlog/helpers/EDGE-302/run.sh OUT_DIR control-e

## Verdict

PASS, first attempt. 34 of 34 checks on the live cluster, which stands in for the in-process one. (a) The drain of a machine with a local volume is refused in 0.010 s with the app and the volume named, the machine reads `active` in 150 of 150 readings and its containers keep their ids; with only the retained volume left the drain and `nca machine leave` are refused too. (b) The drain of the stateless machine completes in 51.3 s, the ready count of every app never falls below the desired count in 492 to 494 samples per app, no pod is scheduled on the machine, and an app that only it could take stays pending afterwards. (c) The drain of the machine whose pods fit nowhere else is refused at once, the machine stays `active`, a new pod is placed on it and nothing stopped. (d) The pod with the external disk stops, is unmounted, the disk is detached and the pod runs on another machine of the zone after 8.4 s. (e) With a copy that never becomes ready the call raises at 31.4 s and the machine is `active` 1.45 s later. (f) 8 drains of a draining machine have one effect. In 20 of 20 seeds no machine is left `draining` after a failed call. On the 3-machine cluster the drain and the leave are refused in 0.020 and 0.121 s, and for 120 s the containers, the file's SHA-256 and the pods are unchanged. The build that drains anyway fails 7 of 8 checks of (a); the build that leaves the machine `draining` fails 3 of 6 checks of (e).

One setup changed after the shake-out, and it stands: the app that only B can take was first deployed during B's drain, and the product then ended the drain as unsafe. That is the record's own rule ("pods that fit nowhere else"), and (b) says "room exists elsewhere", so the counted run deploys that app after the drain and reads the events and containers for the time of the drain.

Named: in (c) the refusal is immediate, so the 30 s timeout plays no part. The samples of (b) have one gap of 1.96 s per app. `machine.drained` is committed before the external disk is detached, and the app with that disk reads `degraded` while its one pod moves. The refusal for a local volume says "volume volume", and the unsafe refusal names the pod without its app.
