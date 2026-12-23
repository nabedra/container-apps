# RES-302: expectations, written before the first run

Product: `nca 1.2.3`, the release build of `dffcb3e0` (sha256 starts `1634b1f4`). Control: the same commit with
`emit-every-pass.patch`.

## Readings

The reading table of `../../README.md` covers none of the names of this record.

1. **"In-process cluster", "3 voters and 2 workers".** A live cluster of Docker machines: controllers m1, m2, m4 and
   workers m3, m5 (2 CPUs, 2 GiB each).
2. **"t=300 a worker joins".** A third worker, m6 (1 CPU, 1 GiB, smaller than a pending pod), joins and is removed again
   after each seed, so that the two workers of the topology are there all the time.
3. **"`capacity_grace` and `capacity_repeat` shortened by configuration (the script's times scale with them)".**
   `/etc/nca/config.json` of every machine: grace 10 s, repeat 200 s, one third of 30 s and 10 m. Script times are one
   third: third pod t=33.3, pod deleted t=66.7, join t=100, "t=600" t=200, the fourth event 200 s after the third,
   "60 s later" 20 s.
4. **"move event times by up to 5 s".** Each action (third pod, delete, join, "room appears", new pods) is moved by a
   seeded uniform value of at most 5 s, not scaled. The seed is `302000 + n`.
5. **"kill the leader twice per seed at random times".** `docker kill` of the leader's machine container, then
   `docker start` as soon as another leader is reported. Two seeded times in t=3 to 330, at least 45 s apart.
6. **"daemon restarts"** (specification): one more `systemctl restart nca` per seed on a seeded machine of the five.
7. **"a handler run finishing without a join"** (specification): an `infrastructure=true` job on `capacity.needed` that
   runs `true` and adds no machine. A responder needs a `MachineScale`: `min=0, max=20`.
8. **"pods go pending for lack of room".** One filler app of 1000 MiB pinned to each of the five machines; the script's
   pods ask 600 MiB, more than any machine has left (about 369 MiB on a controller, 433 MiB on a worker, 460 MiB on
   m6). "Room appears": the filler of m3 is stopped; it is started again after the seed.
9. **"at least 6 events per seed overall".** Two texts: the script lists five events (four of the first episode and
   "one event with a different shortage_id"); the pass line says "at least 6 events per seed overall". Read with the
   specification's "Simultaneous shortages with different zone requirements have separate episodes": when the new pods
   pend, a pod that requires a zone (a persistent volume whose disk is in zone a for even seeds, zone b for odd seeds)
   pends at the same time and must get its own event with its own `shortage_id`. So each seed must have exactly six
   `capacity.needed`: the script's five and that one. Both counts are reported.
10. **"t=30 to 600 at least 80 scheduler passes: no further event"** stands beside "t=100 ... second event" and "t=300
    ... third event". Read as: no event other than the scripted ones. The pass that emits is the leader task
    `capacity_v2`, which runs every `min(grace, repeat) / 4`, at most every 2 s, and also after a commit that concerns
    placement; it writes no log line. Passes are counted as the seconds from the first event to t=200, less the seconds
    without a leader, divided by 2 (the timer alone, so a lower bound). The control emits on every pass, so its event
    count shows the passes directly.
11. A separate step, once in each part, has pods with no zone, a pod of zone a and a pod of zone b pend together.

## What must be observed, per seed

| # | Step | `capacity.needed` | Committed within |
|---|---|---|---|
| E1 | two pods pend | 2 pods, 1200Mi, new id A | 10 s to 15 s after the deploy |
| E2 | a third pod pends | 3 pods, 1800Mi, id A | 0 to 5 s after the deploy |
| - | one pending pod is deleted | none | |
| E3 | m6 joins, nothing fits it | 2 pods, id A | -1 to 5 s after `machine.joined` |
| E4 | 200 s after E3 | 2 pods, id A | 200 s to 205 s after E3 |
| - | m3's filler stopped, pods placed | none; no shortage open in the leader's state | |
| E5 | 20 s later two new pods pend | 2 pods, id B not A | 10 s to 15 s after the deploy |
| E6 | with them the zone pod | 1 pod, `required_zone`, id C not A or B | 10 s to 15 s |

- A bound is extended by the time without a leader plus 5 s when a kill (or the restart of the leader) overlaps the
  window.
- No other `capacity.needed` from the start of the seed to the end of its reset (the script's apps removed, m6 drained
  and removed, the filler started again).
- At least one run of the responder succeeded in the seed.
- A leader change that no kill or restart of the check explains is listed, not judged.
- Over the run: 20 seeds, numbered 0 to 19, in two parts of ten, each part under the shared timed lock after a wait for
  a 1-minute load below 8. The whole needs about 2 hours of cluster time; nothing is cut.
- A 503 and a failed connection are sent again (same idempotency key) for up to 30 s, and counted.

## Negative control

The same check, seed 0, on the build that emits on every pass that finds no room: `count`, `payload` or `times` must
fail because events arrive between the scripted ones.

## Added after the uncounted shake-out, before the counted run

The shake-out (the zone step and seed 0, every check held) showed two elections that no kill explains, at a load of
about 10. So:

- The 20 seeds run in three parts, seeds 0-6, 7-13 and 14-19, each under the shared lock with the zone step first (a
  seed takes about 6.5 minutes; two parts of ten could pass the 90 minutes a lock may be held).
- A span without a leader that the check did not cause (seen in the status of a controller every 0.5 s) extends a bound
  and is taken off the pass count in the same way as one after a kill. No other expectation is changed.

## Changed on 2026-12-23, before the counted run of seeds 7 and 14

The script, its times, the seeds' plans and every expectation above are as they were. What changed, and why:

1. **Who leads.** The controller that is asked must name itself and report its quorum (`quorum_available`): a leader
   without its quorum stays named. In seed 7 a kill hit a machine that no longer led.
2. **A kill that is due waits for a leader**, for up to 300 s, not 30 s: in seed 14 the first kill was given up. The
   restart of a daemon waits the same way before it says whether that machine led. A kill made late is reported with
   the seconds it waited.
3. **Each kill is proved** (new check `seedNN.led`). Before the kill the machine says it leads and its journal agrees,
   with the term of its leader tasks. After it another machine says it leads, with tasks of a higher term started after
   the kill. After the seed, the journals of all three controllers must show: the killed machine's last leadership line
   up to the kill gains it, and no controller had started a higher term by then. The status of the API has no term, so
   the terms are the `term=` of the daemons' journals.
4. **`runner.sh`** runs one part on a GitHub runner (six machines, `/var/lib/nca` on the runner's disk because machines
   are killed): no lock, the same wait for a load below 8. Seeds 7 and 14 run as two jobs at the same time.
