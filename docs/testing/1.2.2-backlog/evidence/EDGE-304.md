# EDGE-304: pods a new machine cannot fix are not counted, zones are reported separately

Second attempt, 2026-12-22, on `dffcb3e0`. This note holds observations only. The expectations are in
`helpers/EDGE-304/expectations.md`: written before the first run (`0169d1d4`), and a section for this attempt added
before its first run (`dc03f741`). No line of the check or its helpers changed between the two attempts.

## What was run, and where

- **Product run: a GitHub runner**, [run 51069372235](https://github.com/nabedra/container-apps/actions/runs/51069372235).
  It built commit `dc03f741` of `bl/EDGE-304` (`daemon/`, `sdk/` and `rust-toolchain.toml` are identical to
  `dffcb3e0`), binary sha256 `150c5cf235577f98e58ae8dc1e202df68dae38ed39732a8ac75e41d778d5a251`, `nca 1.2.3`. Runner:
  4 CPUs, 15,983 MiB, kernel `7.0.0-1024-azure`, Docker 29.4.2. Check time 26 min 57 s, load average 3.41 at the start
  and 0.40 at the end. The record judges no bound in time, four machines are enough and nothing is sent between machines
  (no route, no connection between apps, no worker's log), so it was not run on the laptop. The machines had no
  WireGuard overlay there (`wg could not configure ...` in each daemon's log).
- **Negative control: the laptop** (16 CPUs, kernel `6.18.58.1-microsoft-standard-WSL2`, Docker 29.1.3), mutant built
  from `dffcb3e0`, sha256 `2a86e997547e9d1ba9eb037af2fc3827dc2aee3271f07aa1d35c6c09db450d43`. Load average 10.10 at its
  start, 18.51 when the cluster was enrolled, 26.36 at its end.
- Cluster: four Docker machines of 2 CPUs and 3 GB, controllers m1, m2, m4 (m1 was the leader), worker m3, zones a, b,
  a, b from a fake metadata service. `capacity_grace` 10 s in `/etc/nca/config.json` of every machine; the committed
  value read `10000` (ms) from the state of each controller. Each scenario was held 150 s with 16 samples (15 graces).

The record says "In-process cluster"; it was run on a live cluster with three controllers. How the other words were read
(the volume handler, how a scenario is reached, the two forms of (d) and (e)) is in the expectations file.

A `volume.create` is sent only for a pod that has a machine. So the record's "no machine has room for any of the pods
except in (a)" and its "(d) pod waiting for an unanswered volume.create" can be met together in two ways, and both were
run. d2 and e2 are read as the record's (d) and (e); d1 and e1 are kept beside them.

- **d1, e1**: the pod holds a machine and waits. It asks for 1408 MiB of about 2374 MiB allocatable, so no machine has
  room for a second one.
- **d2, e2**: the same pod, stopped, the label it requires taken off m3, started again. It has no machine and none has
  room for it; its create is still unanswered (d2) or its volume still `failed` (e2).

## Observations, sentence by sentence

Runner run; numbers from `assets/EDGE-304/rerun/runner/`. 33 of 33 checks pass. "Events" are the events of the scenario
from its setup to the end of its window.

| Scenario | State at all 16 samples | `capacity.needed` | Episodes opened |
|---|---|---:|---:|
| a, pull refused | pod `failed` on m1 ("pull failed: the registry refused access ..."), 0.1 CPU and 64 MiB allocated there; 38 answers 401 to m1 | 0 of 3 events | 0 |
| b, app stopped | status `stopped`, declared 1 replica of 41 GiB, no pod | 0 of 3 events | 0 |
| c, local volume, machine unreachable | m3 `unreachable`; c1 `pending` on m3; c2 `pending` with no machine ("waiting for machine 0000000000000003, which holds its local volume, ...") | 0 of 26 events | 0 |
| d1, create unanswered, pod placed | `pending` on m2, "waiting for volume disk-0: volume.create sent, no answer yet", volume `creating` | 0 of 5 events | 0 |
| e1, volume failed, pod placed | `pending` on m4, volume `failed` | 0 of 5 events | 0 |
| d2, create unanswered, no machine | `pending`, no machine, volume `creating` | 0 of 8 events | 0 |
| e2, volume failed, no machine | `pending`, no machine, volume `failed` | 0 of 11 events | 0 |

"Episodes opened" is the change of `shortage_seq` in the leader's state: 0 means nothing was counted at any time. In d2
the pod's message was, at all 16 samples, "no eligible machine satisfies required labels edge304=w (no machine has room:
needs 0.1 CPU, 1408Mi memory, 0 disk); waiting for volume disk-0: volume.create sent, no answer yet"; in e2 the same up
to the semicolon and then "volume disk-0 failed: provider reported a permanent create failure (reference c0c71908a185)".

- **(a)** "an image whose pull fails (unauthorized) on a machine with room: the pod is placed and holds its room": seen.
  **Zero events**: seen. Guard (not part of the record): with the layers let through and the app restarted the pod
  became `ready`.
- **(b)** zero events: seen. Guard: `apps.start` was followed by one `capacity.needed` for the 41 GiB pod.
- **(c)** zero events: seen, for a slot placed before the outage and for a slot that got its pod during it.
- **(d)** zero events: seen, with no machine (d2) and with the pod placed (d1).
- **(e)** zero events: seen, with no machine (e2) and with the pod placed (e1).
- **(f)** one fixable pod (0.375 CPU, 40 GiB) with three unfixable ones pending (the c2 slot with m3 unreachable, a
  placed pod with an unanswered create, a placed pod with a failed volume): no event in the 30 s before it, then **one**
  event, `pending_pods` 1, `requested` and `largest_pod` `{cpu 0.375, memory "40Gi", disk "0"}`, `required_zone` null.
  Seen. Two of the three hold a machine (the d1/e1 form); (f) was not run with pods of the d2/e2 form.
- **(g)** the pod of the refused image had its machine at every sample and no episode was ever opened for it. In (f)
  the deploy was sent at 13:56:48.056, `pending_since` is 13:56:48 (whole seconds) and the event was committed 10.9 s
  after the send (grace 10 s), while the unfixable pods had been pending for more than 30 s. Seen.
- **(h)** three pods with no machine (42 GiB, disk in zone a; 43 GiB, disk in zone b; 44 GiB, no volume; both volumes
  `available`): **three** events. `sh-2`: 44 GiB, `required_zone` null (`preferred_zone` "a"); `sh-3`: 43 GiB, "b";
  `sh-4`: 42 GiB, "a"; each `pending_pods` 1. Seen.
- **Negative control** (`count-every-pending-pod.patch`, scenario a only): `a.state` holds (16 samples, 54 answers 401)
  and `a.zero` fails: one `capacity.needed` among 4 events, `pending_since` 13:32:29, `pending_pods` 1, `requested`
  0.1 CPU and 64 MiB, for the pod that holds its room on m1. Seen. The control's script exits 1.

The run's other `capacity.needed` events are the guard after (b) (one), (h) (three) and (f) (one): five in all. No `503`
without a leader was answered in either counted run.

## Where the product leaves them out

At `dffcb3e0`: `scheduler::pending_for_room` (`daemon/src/scheduler/mod.rs:617`) drops at line 624 every unplaced pod
for which `volume_rule::waits_for` (`daemon/src/scheduler/volume_rule.rs:21`) answers; its input is
`volumes_v2::volume_waits` (`daemon/src/state/volumes_v2.rs:1151`), the volumes that are `creating`, `attaching`,
`resizing` or `failed`. `shortage::pending_pods` (`daemon/src/state/shortage.rs:763`) takes its pods from there.

## Harness faults and reruns

The counted product run and the control were each made once and nothing of them was run again. Before them, uncounted,
one shake-out on the laptop with `nca-dffcb3e0` and a 20 s window over all nine scenarios: every check passed (load
average 5.07 to 9.77).

## Not covered

- An unanswered `volume.attach` or `volume.resize` (named by the SPEC, not by the pass criteria).
- That a pod with no machine is counted once its volume is answered (the product's documented behaviour since
  `dffcb3e0`; no sentence of the pass criteria asks for it).
- A pod left without a machine by a lost or removed machine; d2 and e2 reach that state by a label.
- "A pod that becomes fixable (the image becomes pullable) starts counting": a pod whose image cannot be pulled has a
  machine and never waits for room, so there is nothing to start counting; only the guard after (a) makes it pullable.
- A webhook as the volume handler, job runs, a `MachineScale`.

## First attempt, on `be1fcf99`

Same check, [run 51011164171](https://github.com/nabedra/container-apps/actions/runs/51011164171) (it built `020b214f`,
product equal to `be1fcf99`). (a), (b), (c), d1, e1, (f), (g) and (h) were observed as above. **d2 and e2 each produced
one `capacity.needed`** (`pending_pods` 1, `requested` 0.1 CPU and 1408 MiB, `required_zone` "a"): the pod that waited
for the unanswered create and the pod whose volume had failed were counted. The control, built from `be1fcf99`, failed
`a.zero`. Its data is in `assets/EDGE-304/runner/` and `control/`.

## Evidence

`assets/EDGE-304/rerun/runner/` and `rerun/control/`: `checks.txt`, `observations.txt` (the run log), `events.jsonl.gz`
(every event, with its scenario), `samples-<scenario>.jsonl.gz`, `proxy.jsonl.gz`, `setup.json`, the daemons' journals,
and for the runner `runner.txt` and the console log `check.log.gz`.

## Rerun

The product run (about 30 minutes; the script makes its own cluster):

    export LIVE_PREFIX=nca-bl-edge304 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-304/run.sh OUT_DIR

The negative control, after `~/nca123/bin/live clean` (`helpers/EDGE-304/count-every-pending-pod.patch` built with
`~/nca123/bin/mutant <patch> ~/nca123/rel/mut-EDGE-304 dffcb3e0`):

    NCA_BIN=~/nca123/rel/mut-EDGE-304 bash docs/testing/1.2.2-backlog/helpers/EDGE-304/run.sh OUT_MUT a

## Verdict

PASS, on the second and last attempt. Counted on a GitHub runner, 33 of 33 checks, each scenario held 150 s at a grace of 10 s. No `capacity.needed` and no shortage episode in (a) the refused pull, where the pod holds its machine and its room at all 16 samples, (b) the stopped app, (c) the local volume on an unreachable machine, (d) the unanswered `volume.create` and (e) the failed volume. (d) and (e) ran in two forms: the pod with no machine, which is the record's "no machine has room for any of the pods", and the pod that holds a machine; the product asks for a volume only after a first placement, so the first form is made by stopping the app, taking the required label off the machine and starting the app. (f) one event with `pending_pods` 1 and `requested` equal to the fixable pod, none in the 30 s before it. (g) the deploy was sent at 13:56:48.056 and `pending_since` reads 13:56:48. (h) three events with their own `shortage_id` and `required_zone` "a", "b" and null. The build that counts every pending pod emits an event in (a).

First attempt, on `nca-be1fcf99`: in the first form of (d) and (e) one `capacity.needed` was committed each. Fixed by #591; the pod's message now names the volume it waits for.

Named: in (f) two of the three unfixable pods hold a machine. An unanswered attach or resize, and a pod counting again once its volume is answered, were not run by the tester; the implementer saw the second once.
