# EDGE-304: pods a new machine cannot fix are not counted, zones are reported separately

First attempt, 2026-12-22. This note holds observations only. The expectations are in
`helpers/EDGE-304/expectations.md`, committed before the first run (`0169d1d4`).

## What was run, and where

- **Product run: a GitHub runner**, [run 51011164171](https://github.com/nabedra/container-apps/actions/runs/51011164171).
  It built commit `020b214f` of `bl/EDGE-304` (`daemon/` and `sdk/` are identical to `be1fcf99`), binary sha256
  `34d4046b3c7ee2d2fb4c6ab97ea6b7603b469acc2e8407cab8f9fb9f8c511d28`, `nca 1.2.3`. Runner: 4 CPUs, 15,700 MiB, kernel
  `7.0.0-1021-aws`, Docker 29.4.2. Check time 26 min 27 s. The record judges no bound in time, four machines are enough
  and nothing is sent between machines (no route, no connection between apps, no worker's log), so it was not run on the
  laptop. The machines had no WireGuard overlay there (`wg could not configure ...` in each daemon's log).
- **Negative control: the laptop** (16 CPUs, kernel `6.18.58.1-microsoft-standard-WSL2`, Docker 29.1.3), mutant built
  from `be1fcf99`, sha256 `32b5cf9fe5b970751c8099031e76ada3b42d8ba9883aa28ce808d228cf54e699`. Load average 11.74 at its
  start, 27.81 when the cluster was enrolled, 17.00 at its end.
- Cluster: four Docker machines of 2 CPUs and 3 GB, controllers m1, m2, m4 (m1 was the leader), worker m3, zones a, b,
  a, b from a fake metadata service. `capacity_grace` 10 s in `/etc/nca/config.json` of every machine; the committed
  value read `10000` (ms) from the state of each controller. Each scenario was held 150 s with 16 samples (15 graces).

The record says "In-process cluster"; it was run on a live cluster with three controllers. How the other words were read
(the volume handler, how a scenario is reached, the two forms of (d) and (e)) is in the expectations file.

A `volume.create` is sent only for a pod that has a machine (`daemon/src/volumes/mod.rs`, `plan`). So the record's "no
machine has room for any of the pods except in (a)" and its "(d) pod waiting for an unanswered volume.create" can be
met together in two ways, and both were run:

- **d1, e1**: the pod holds a machine and waits. It asks for 1408 MiB of about 2374 MiB allocatable, so no machine has
  room for a second one.
- **d2, e2**: the same pod, stopped, the label it requires taken off m3, started again. It has no machine and none has
  room for it; its create is still unanswered (d2) or its volume still `failed` (e2).

## Observations, sentence by sentence

Runner run; numbers from `assets/EDGE-304/runner/`. "Events" are all events of the scenario from its setup on.

| Scenario | State at all 16 samples | `capacity.needed` | Episodes opened |
|---|---|---:|---:|
| a, pull refused | pod `failed` on m1 ("pull failed: the registry refused access ..."), 0.1 CPU and 64 MiB allocated there; 38 answers 401 to m1 | 0 of 3 events | 0 |
| b, app stopped | status `stopped`, declared 1 replica of 41 GiB, no pod | 0 of 3 events | 0 |
| c, local volume, machine unreachable | m3 `unreachable`; c1 `pending` on m3; c2 `pending` with no machine ("waiting for machine 0000000000000003, which holds its local volume") | 0 of 24 events | 0 |
| d1, create unanswered, pod placed | `pending` on m2, "volume.create sent, no answer yet", volume `creating` | 0 of 5 events | 0 |
| e1, volume failed, pod placed | `pending` on m4, volume `failed` | 0 of 5 events | 0 |
| **d2, create unanswered, no machine** | `pending`, no machine, volume `creating` | **1** of 9 events | **1** |
| **e2, volume failed, no machine** | `pending`, no machine, volume `failed` | **1** of 12 events | **1** |

The two events (`pending_since` 08:46:31 and 08:49:06, emitted 12 s and 11 s after their episodes opened) both say
`pending_pods` 1, `requested` 0.1 CPU and 1408 MiB, `required_zone` "a", `requires` `{"edge304": "w"}`, reason
`pending`: they count the pod that waits for the unanswered create (d2) and the pod whose volume failed (e2). In both, the
pod's `message` names the missing label and the lack of room, not the volume. The other scenarios opened no episode at
all (`shortage_seq` of the leader's state unchanged), so nothing was counted in them at any time.

- **(a)** "an image whose pull fails (unauthorized) on a machine with room: the pod is placed and holds its room": seen.
  **Zero events**: seen. Guard (not part of the record): with the layers let through and the app restarted the pod
  became `ready`.
- **(b)** zero events: seen. Guard: `apps.start` was followed by one `capacity.needed` for the 41 GiB pod.
- **(c)** zero events: seen, for a slot placed before the outage and for a slot that got its pod during it.
- **(d)** zero events: seen with the pod placed (d1); **not so** with the pod that has no machine (d2: one event).
- **(e)** zero events: seen with the pod placed (e1); **not so** with the pod that has no machine (e2: one event).
- **(f)** one fixable pod (0.375 CPU, 40 GiB) with three unfixable ones pending (the c2 slot with m3 unreachable, a
  placed pod with an unanswered create, a placed pod with a failed volume): no event in the 30 s before it, then **one**
  event, `pending_pods` 1, `requested` and `largest_pod` `{cpu 0.375, memory "40Gi", disk "0"}`, `required_zone` null.
  Seen. The three unfixable pods of (f) are of the d1/e1 form for the volumes; (f) was not run with the d2/e2 form,
  which d2 and e2 show to be counted.
- **(g)** the pod of the refused image had its machine at every sample and no episode was ever opened for it. In (f)
  the deploy was sent at 08:58:33.625, `pending_since` is 08:58:33 and the event was committed 10.2 s after the send
  (grace 10 s), while the unfixable pods had been pending for more than 30 s. Seen.
- **(h)** three pods with no machine (42 GiB, disk in zone a; 43 GiB, disk in zone b; 44 GiB, no volume; both volumes
  `available`): **three** events. `sh-4`: 44 GiB, `required_zone` null (`preferred_zone` "a"); `sh-5`: 42 GiB, "a";
  `sh-6`: 43 GiB, "b"; each `pending_pods` 1. Seen.
- **Negative control** (`count-every-pending-pod.patch`, scenario a only): `a.state` holds (16 samples, 54 answers 401)
  and `a.zero` fails: one `capacity.needed`, `pending_since` 08:42:38, `pending_pods` 1, `requested` 0.1 CPU and 64 MiB,
  for the pod that holds its room on m1. Seen.

No `503` without a leader was answered in either counted run.

## Where the product counts them

At `be1fcf99`: `shortage::pending_pods` (`daemon/src/state/shortage.rs:762`) takes every pod of
`scheduler::pending_for_room` (`daemon/src/scheduler/mod.rs:616`), which runs the placement pass (`pass`, line 397).
That pass leaves out quota, a local volume's home and unresolved images and keeps a disk's zone, but reads no volume
state, so a pod with no machine is counted whether its volume is `creating` or `failed`. Smallest reproduction: an app
with a `persistent` volume and `requires={"k": "v"}`, one machine with that label; once `volume.create` is out, stop the
app, take the label off, start it; after `capacity_grace` one `capacity.needed` (answer `:failed` before the stop for the
failed volume).

## Harness faults and reruns

The counted product run and the control were each made once and nothing of them was run again. Before them, uncounted,
a shake-out on the laptop with a 20 s window:

1. All scenarios: (a) stopped at the deploy (`image ... was not found`) because `proxy.py` passed on only the last
   `Accept` line; (h) stopped because it waited for `attaching`, while a create answered `done` leaves the volume
   `available`. The other scenarios ran through, and d2 and e2 already showed their events. The expectations for them
   were not changed. One sentence of the expectations file was corrected (the disks of (h) are answered once, not twice).
2. (a) and (h) again: stopped in `up.sh`, which truncated `daemon.json` while reading it.
3. (a) and (h) again: passed.

## Not covered

- An unanswered `volume.attach` or `volume.resize` (named by the SPEC, not by the pass criteria).
- A pod left without a machine by a lost or removed machine; d2 and e2 reach that state by a label.
- "A pod that becomes fixable (the image becomes pullable) starts counting": a pod whose image cannot be pulled has a
  machine and never waits for room, so there is nothing to start counting; only the guard after (a) makes it pullable.
- A webhook as the volume handler, job runs, a `MachineScale`.

## Evidence

`assets/EDGE-304/runner/` and `control/`: `checks.txt`, `observations.txt` (the run log), `events.jsonl.gz` (every
event, with its scenario), `samples-<scenario>.jsonl.gz`, `proxy.jsonl.gz`, `setup.json`, the daemons' journals, and for
the runner `runner.txt` and the console log `check.log.gz`.

## Rerun

The product run (about 30 minutes; the script makes its own cluster):

    export LIVE_PREFIX=nca-bl-edge304 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-304/run.sh OUT_DIR

The negative control, after `~/nca123/bin/live clean` (`helpers/EDGE-304/count-every-pending-pod.patch` built with
`~/nca123/bin/mutant <patch> ~/nca123/rel/mut-EDGE-304 be1fcf99`):

    NCA_BIN=~/nca123/rel/mut-EDGE-304 bash docs/testing/1.2.2-backlog/helpers/EDGE-304/run.sh OUT_MUT a
