# EDGE-022 Machine without free pod address ineligible

Product: commit `be1fcf99`, binary `nca 1.2.3`, sha256 `9edad2e8…4e595271`. Check: `helpers/EDGE-022/` (`check.py` as of
commit `20b80aff`). `daemon/src` and `sdk/python/src` of that commit equal `be1fcf99`. The expectations and readings were
written before the counted run, in `helpers/EDGE-022/EXPECTATIONS.txt`. All times are UTC, 2026-12-21 and 2026-12-22.

Machines: three Docker containers that run systemd and their own Docker (not virtual machines), 2 CPUs and 3 GB each, all
three controllers, initialised with `nca init --machine-prefix 29`. Host: 16 CPUs, 23 GiB, kernel
`6.18.58.1-microsoft-standard-WSL2`, Docker 29.1.3, Docker 26.1.5 inside the machines, Python 3.14.4.

The record's "in-process" part, the simulated cluster, was run on this live cluster of three controllers: 50 seeds, each
from an empty cluster, the seed drawing which controller takes each deploy and the pause before it.

## Readings where the record and the product differ

The record: "redeploy an app requesting 0.001 CPU". `docs/api/v3.md`: "Each missing or null maximum uses that resource's
reservation. CPU uses cores in increments of 0.001." A pod of such an app without `max_cpu` does not start: the cap becomes
a CFS quota of 100 us in 100000 us, which the kernel refuses (`daemon/src/docker.rs:1475-1476`). The app of the check
therefore also sets `max_cpu=0.01`. This was settled after an uncounted shake-out and before the counted run. The app as
the record writes it was deployed once in the counted run and failed (see "Also observed").

"A scale two lower": two lower than the scale that left a pod pending (16), so 14.

## Where and when the counted run was made

On the laptop, not on a GitHub runner: the runner's fixture runs `nca init` without `--machine-prefix`, so it cannot give
/29 blocks, and the run is longer than 40 minutes. The record sets no bound in time.

| Piece | Cluster | Start, 1-min load | End, 1-min load | Load at the seed ends | Seconds per seed |
| --- | --- | --- | --- | --- | --- |
| part L, seeds 1-12 | first | 22:00:44, 9.40 | 23:06:43, 5.76 | 0.54 to 7.99 | 270.6 to 293.6 |
| seeds 13-28 | first | 23:06:52, 5.26 | 00:21:57, 5.87 | 0.50 to 11.78 | 270.9 to 300.5 |
| seeds 29-43 | first | 00:22:04, 5.67 | 01:35:40, 0.66 | 0.66 to 23.84 | 270.3 to 365.2 |
| seeds 44-50 | second | 08:01:29, 10.40 | 08:41:33, 28.02 | 11.51 to 28.81 | 303.0 to 363.0 |

The third piece was cut. The process that ran it ended while seed 44 was running (the last line it wrote is the start of
seed 44, 01:35:40), and the WSL distribution powered off at 01:39:47 (host journal), which stopped the cluster's
containers. Before that cluster was removed, the daemon journals were copied out of its stopped machines. A second cluster
was brought up with the same commands, binary and settings, and ran seeds 44 to 50; seed 44 was run again from its start.
No seed with a complete result was run again, and neither was part L.

The cut lost one thing: a piece writes its `results-*.json` when it ends, so the third piece has none. For seeds 29 to 43
there are the `seed N done: 0 failing checks` lines and no `FAIL` line in `check.log`, and each seed's observations in
`seeds.jsonl.gz`, but not the list of its passed checks. The third piece's closing look for "address already in use" did
not run either; the same count was taken from the copied journals.

## Observed, sentence by sentence

Checks with a saved result (part L, seeds 1 to 28 and 44 to 50): 2094, of which 1 failed (the probe below); 57 per seed.

**"3 machines with `--machine-prefix 29`, 50 seeds: redeploy an app requesting 0.001 CPU with `scale` raised by one at a
time until a pod stays pending."** In 50 of 50 seeds the first scale with a pod that stayed pending was 16 (800 deploys in
all). 15 pods were placed and 1 was pending, with no machine and no address: `no machine has room: needs 0.001 CPU, 16Mi
memory, 0 disk`. Each machine then still had 1.745 CPU cores and 2439407207 bytes of memory free.

**"At that moment the pods on each machine hold every address of its block other than the network, broadcast and gateway
addresses, all distinct."** In 50 of 50 seeds, `docker network inspect nca` and the API gave the same addresses:

| Machine | Block | Gateway | Pod addresses held |
| --- | --- | --- | --- |
| m1 | 100.64.0.0/29 | .1 | .2 .3 .4 .5 .6 |
| m2 | 100.64.0.8/29 | .9 | .10 .11 .12 .13 .14 |
| m3 | 100.64.0.16/29 | .17 | .18 .19 .20 .21 .22 |

15 distinct addresses; .0, .7, .8, .15, .16 and .23 and the gateways were never a pod's.

**"Redeploy with a `scale` two lower: none pending."** In 50 of 50 seeds, at scale 14: 14 placed (4, 5 and 5 per machine),
none pending, runtime and API equal.

**"A rolling update completes with each surge pod on a free address."** 50 of 50 deployments became ready, in 190.3 to
280.8 s. 700 surge pods were scheduled; at the commit of its `pod.scheduled` event each had an address that no unstopped
pod held, in each case the only free address of the cluster and one that an earlier pod of the seed had released. 2511
committed pod events: no pod failed, none changed its address, none was given a held address, no machine held more than 5
pods. 24658 samples during the updates: none showed two pods on one address, a network, broadcast or gateway address on a
pod, or more than 5 containers on a machine; at most 15 pods were placed, and at most 1 was pending.

**"Live cluster of 3 VMs at `/29`: the same, read from the container runtime's network inspection."** Part L, on the freshly
initialised first cluster (267.2 s, load 5.97 at its start and 2.08 at its end): a pod stayed pending first at scale 16; the
network inspection showed the 5 addresses of each block above, 15 distinct; at 14 none was pending (4, 5 and 5); the rolling
update was ready in 187.9 s, its 14 surge pods each on a free address, 493 samples without a duplicate. The three machines
are Docker containers.

**The specification's last sentence (scale up and down, rolling updates, cron and handler runs), on a full cluster:**

- At scale 15, a changed environment value: for 30 s (15 samples) one surge pod was pending with no address, the same 15 old
  pods ran, 15 containers, and the deployment was not ready. Scaled to 14 it became ready in 185.9 s (493 samples, checks
  as above).
- At scale 15, a job with `schedule="* * * * *"` and a job with `on=["app.created"]` each made a run; for 20 s (10 samples)
  both were `pending` and no container was added. At scale 13 both ran, on .6 (m1) and .21 (m3): 15 containers with 15
  distinct addresses.

**Daemon logs.** No `address already in use` line on any machine of either cluster (`daemon-log-counts.txt`).

**"Negative control: a build that counts only CPU and memory places a pod with no free address and fails."** The build is
`be1fcf99` with `count-cpu-memory-only.patch`, unoptimized, sha256 `f79a52f1…12626a56b`, run on part L and seed 1 (08:44:33
to 09:04:32, load 8.07 to 18.00). The check exited 1: 17 of 147 checks failed, 16 besides the probe.

- In both fills the step to scale 16 ended by timeout (60.5 s and 60.1 s) with 16 pods placed and none pending.
- The API listed two pods on 100.64.0.2 of m1; the runtime showed 5 containers there.
- The 16th pod failed: `docker: 503 no available addresses on this pool`. The events show it was given an address that
  another pod held, as the sixth pod of its machine.
- At scale 15 with a changed environment value the surge pod was placed (16 placed, none pending).
- The steps at scale 14 and the rolling updates that followed them (part L and seed 1) still passed. The full-cluster
  rolling update, scaled to 14, failed one check: its first sample still showed two pods on one address.
- The search of the daemon logs for `address already in use` found nothing under this build either, so it does not tell
  the two builds apart.
- The two checks on cron and handler runs on a full cluster also **passed** under this build, so they do not tell the two
  builds apart: the log shows that the handler run was placed and its container failed to start for lack of an address,
  while the check reads the run's state and the containers, not the run's machine.

**"Evidence: commit hash, seeds, command, and Actions run URL or local run log."** Commit `be1fcf99`; seeds 1 to 50, and 0
for part L; the command below; the run log in `check.log.gz`.

## Also observed

- A pod of an app with `reserved_cpu=0.001` and no `max_cpu` was accepted by the API and failed:
  `failed to write "100 100000": write …/cpu.max: invalid argument`. It held an address of its block while failed.
- The Raft leader changed during the counted run with no check failing: five changes between 00:32:19 and 00:41:58 (seeds
  31 and 32), and three at 08:04:49, 08:19:01 and 08:20:44 (seeds 44, 46 and 47).

## Limits of the check

- It has no retry of its own for a `503` that names no leader. No check met one (no exception, no sampler error). Its waits
  for an empty cluster and for runs try again after any error and do not count the tries.
- One size of block (/29), three machines, no machine drained or lost.
- The rolling update of the full-cluster case is checked by samples, not by the order of committed events.

## Shake-outs, not counted

Two one-seed shake-outs on the first day. The first stopped on a fault of the check (it read `status` where the API says
`state`). The second ran every step, with only the probe failing. One line of `check.py` changed after the second (the first
read of events now sends no `cursor`), before the counted run.

## Files

`assets/EDGE-022/`: `summary.txt` (totals, from `helpers/EDGE-022/summarise.py`), `check.log.gz`, `results.jsonl.gz`,
`seeds.jsonl.gz`, `live.json.gz` (part L), `pieces.txt`, `env-first-cluster.txt`, `env-second-cluster.txt`,
`daemon-log-counts.txt`, and the same for the control under `control-*`.

## Rerun

    export LIVE_PREFIX=nca-bl-edge022 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9
    bash docs/testing/1.2.2-backlog/helpers/EDGE-022/run.sh OUT_DIR

Negative control (part L and seed 1):

    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-022/count-cpu-memory-only.patch ~/nca123/rel/mut-EDGE-022 be1fcf99
    NCA_BIN=~/nca123/rel/mut-EDGE-022 CHECK_ARGS="--seeds 1" bash docs/testing/1.2.2-backlog/helpers/EDGE-022/run.sh OUT_DIR

## Verdict

PASS, first attempt, with one reading (see Readings settled later): the app reserves 0.001 CPU and sets `max_cpu=0.01`. In 50 of 50 seeds the first pod that stays pending is the sixteenth: 15 are placed, five on each machine, on the five addresses of each /29 block that are not the network, broadcast or gateway address, all 15 distinct, and each machine still has 1.745 cores and 2.4 GB free. At a scale of 14 none is pending, and the rolling update becomes ready in 50 of 50 seeds with each of the 700 surge pods on an address that was free when it was committed. 24,658 samples show no address held twice and none of the three reserved addresses. The live part reads the same from Docker's network inspection; with the cluster full, the surge pod of an update and the runs of a scheduled and an event job stay pending and start once an address is free. The control that counts only CPU and memory places the sixteenth pod, the API lists two pods on one address and the start fails with `no available addresses on this pool`: 16 checks fail.

The take-over: a login that expired stopped the first tester after seed 43, and the laptop's Linux system shut down later, so seeds 44 to 50 ran on a second cluster. Seed 44 was cut and ran again from its start; nothing with a complete result ran twice. For seeds 29 to 43 the note has each seed's observations and its "0 failing checks" line, not the list of checks.

Named: a defect outside this record's guarantee. The API accepts `reserved_cpu=0.001` with no `max_cpu`, and the pod then fails to start with `cpu.max: invalid argument`, because the cap that defaults to the reservation is below the kernel's minimum (`daemon/src/docker.rs:1475`); the failed pod keeps its address. The machines are Docker machines, not VMs. The control passes the two job-run checks, which read the run's state and not its machine.
