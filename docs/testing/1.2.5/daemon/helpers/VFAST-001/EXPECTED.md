# VFAST-001: what is expected, fixed before the first run

Record: [speed.csv](../../rubrics/speed.csv). Written before any run of this check. The cluster, image and
rules for samples are those of [VSTART-001](../../../../1.2.4/daemon/helpers/VSTART-001/EXPECTED.md), with the
changes of [its final round](../../../../1.2.4/daemon/helpers/VSTART-001/final/EXPECTED.md).

A short trial (1 warm-up and 2 repetitions of each part) may follow this file's commit, to see that the
harness works on `nca setup`. Its numbers are not evidence and nothing here changes because of them.

## Builds

| Part | Binary | Product commit |
|---|---|---|
| Under test | `~/nca127/rel/nca-125-6b8e39dc` | `release/1.2.5` at `982a4fc9` |
| Control | `~/nca127/rel/nca-124-573ac3c5` | `release/1.2.4` at `573ac3c5` |

Both with the same scripts and the SDK of `982a4fc9`. One run of each: one cluster per build, part (1),
then part (2) on the same cluster, then the CPU limits.

## Part (1): the first deploy

The 210 samples of VSTART-001's check: a `cluster.deploy` of a new app with `scale=3`, 5 warm-ups and 70
counted repetitions, each sample from the send to the arrival of that pod's `pod.ready` at the watch,
30.000 s at most.

## Part (2): one more pod

- One app `vf-one`, `App(..., port=80, scale=1)` with the SDK's defaults, deployed once.
- Before every repetition (warm-ups too) the app has had exactly one pod, Ready, and one container on the
  three machines, for 10 s.
- One repetition: note the time, `cluster.deploy` of the same declaration with `scale=2` (the SDK's way to
  change an app's scale), take the `pod.ready` of the new pod from the watch, GET the pod from its machine,
  deploy `scale=1`, wait until one pod and one container are left.
- 5 warm-ups, 70 counted: 70 samples.

## Statistics

Nearest rank: part (1) p50 is rank 105 of 210, p95 rank 200, p99 rank 208. Part (2) p50 is rank 35 of 70,
p95 rank 67, p99 rank 70.

## Readings

Each gives both texts and what is checked.

1. **The cluster's own containers.** The record: "no container or network sandbox exists that belongs to
   no deployed app". `docs/api/v3.md` and `daemon/src/proxy/mod.rs`: every ingress machine runs the proxy
   `nca-caddy` and its resolver `nca-caddy-dns`, which are no app's and are there with no app deployed.
   Read literally the sentence cannot be true on an ingress machine. Checked: these two containers, and
   what they held before the first deploy, are the cluster's own; anything else counts.
2. **"Sandbox".** Observed on each machine before every repetition of part (1): all containers (any state),
   every network namespace kept by a file (`/run/docker/netns`, `/run/netns`) or held by a process
   (`lsns`), every veth interface and every directory of `/var/lib/nca/runtime/pods`. The first
   observation, before the first deploy, is the baseline: it must hold no container but the two above.
   A later one with another container, namespace, veth or pod directory is "something of no app".
3. **"The CPU limit it declared".** The app declares none itself, so the SDK's default stands:
   `reserved_cpu` 0.25 and `max_cpu` the same. The product creates a pod without the limit and sets it
   when the pod is Ready (`daemon/src/docker.rs:1268`). "At the end" is read as: after the counted parts,
   on two pods of `vf-one` and three of a second app with `scale=3`, each Ready for 15 s. Expected in each
   cgroup: `cpu.max` = `25000 100000`, and what `cluster.apps.pods` reports as `max_cpu` is 0.25.
4. **"Has been ready for 10 s"** is read of every repetition, not only the first.

## Expectations

| Sentence | Observed true when |
|---|---|
| Healthy cluster of 3 machines with room, image on every machine, no health check | 3 active machines before and after each part; `docker image inspect` succeeds on all 3 before every repetition |
| Part (1): p50 at most 0.200 s, p95 at most 0.400 s | ranks 105 and 200 of the 210 samples of the build under test |
| Part (2): p50 at most 0.200 s, p95 at most 0.400 s | ranks 35 and 67 of the 70 samples of the build under test |
| Time includes the call, ends at the event's arrival | by construction |
| An HTTP GET to every pod on receipt of its Ready answers 200 | 210 of 210 and 70 of 70, warm-ups too |
| A pod is never reported Ready before its port accepts connections | the GETs above |
| Before every repetition of (1) no container of the app exists on any machine | VSTART-001's step 1, 75 of 75 |
| ... and no container or network sandbox that belongs to no deployed app; nothing is prepared | reading 1 and 2: no difference from the baseline in any of the 75 observations, and the baseline holds only the two containers |
| At the end every pod has the CPU limit it declared | reading 3 |
| Report min, p50, p95, p99, max of each part | tables |
| No sample discarded | by construction |
| Control: p50 above 0.200 s in both parts | ranks 105 of part (1) and 35 of part (2) of `573ac3c5` |
| Load below 8 at the start of each counted part, no compile job | recorded at each start; wait up to 30 minutes, then run and say so |

Evidence: commit hashes, binary SHA-256, `uptime` at the start and end of each counted part, all samples,
the scripts, their logs, the Docker events and the daemons' journals.
