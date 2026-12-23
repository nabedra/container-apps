# COR-310 expectations, fixed before any run

## The pass criteria, sentence by sentence

1. "In-process, simulated clock, 20 seeds."
2. "Fixtures: (a) three workers of 4 cores each running 2 cores of pods: removing any one fits, removing two does not: exactly one machine is reported, never two;"
3. "after that machine is drained and removed, the other two are not reported."
4. "(b) two workers at 1 core and a third at 1 core: any two removable together: both reported."
5. "(c) empty controller: never reported."
6. "(d) an empty worker holding only a retained local volume: never reported."
7. "(e) a worker whose pod has an external disk in zone a with room only in zone b: not reported; with room in zone a: reported."
8. "(f) a worker whose only pod is arm64-only while the others are amd64: not reported."
9. "Random phase: 20 seeds of random clusters; a brute-force oracle over machine subsets checks that every reported set is removable together;"
10. "at least 8 seeds report a non-empty set (non-vacuous)."
11. "Negative control: a per-machine evaluation assuming each machine's spare room independently reports two machines in (a)."
12. "Evidence: commit hash, seeds, fixtures, reported sets, run log."

## How the record is read on 1.2 (what no reading table covers is marked)

| The record says | Read as |
|---|---|
| In-process cluster (not in any table) | A live cluster of Docker machines (systemd containers, each capped at 4 CPUs and 3 GiB, its own Docker, `/var/lib/nca` on a tmpfs): 3 controllers m1, m2, m3 and workers m4 to m6 (m7 joins for the random phase) |
| simulated clock (not in any table) | The real clock, with `idle_after` set to 5 s (default 5 min) in `/etc/nca/config.json` of every machine before `nca init`. No `MachineScale` is declared |
| reported idle (not in any table) | Two observables: `Machine.idle_since` (`GET /v3/machines`) and the `machine.idle` event with the same machine and `idle_since`. A machine **is** reported when it has both. A machine is **not** (never) reported when in the whole window it has no `idle_since` in any sample and no `machine.idle` event. The oracle judges the set of machines that have an `idle_since` (which holds every machine that had its event) |
| workers of 4 cores | 4-CPU machine containers; the allocatable CPU is whatever the API reports (the daemon keeps some back) |
| 2 cores of pods; 1 core | Two pods of `reserved_cpu` 1.0; one pod of 1.0. A pod is an `App` with `port=None` (table: `cpu` is `reserved_cpu`) |
| "two workers at 1 core and a third at 1 core: any two removable together: both reported" | Three workers with 1 core of pods each. Any two can be removed together, all three cannot: exactly two of them are reported |
| (not in the record) | Fixture pods carry `requires={"pool": "work"}`, a label only the workers have. Without it a controller's room would take the pods and (a)'s "removing two does not fit" would be false. A pod is put on the intended worker by taking the label from the other machines for the time of that deploy, then giving it back |
| local persistent volume | `Volume(type="local")` (table); retained: `retain=True` and the app removed |
| external disk (not in any table) | `Volume(type="persistent")` with a volume handler declared (a `Job` on `volume.*` with `infrastructure=True`); a script answers the requests of `GET /v3/volumes` with a loop device on the machine, as in REC-009 |
| zone | What the machine's cloud instance metadata says: a fake metadata service (`imds.py`, `metadata_url` of the config file), as in COR-307 |
| spread rules | In 1.2 spreading ranks the candidates and never keeps a pod pending. The specification says "placed ... under fit, architecture, spread and zone rules"; the oracle does not treat spread as a limit on what fits |
| voter or controller | The 3 controllers are also the 3 voters. A voter that is not a controller is not made |

## "20 seeds"

Two readings: (i) the header's "20 seeds" are those of the random phase, which names 20 seeds itself; (ii) the
fixtures are run under 20 seeds too. (ii) is run, which holds (i). A fixture seed
(`random.Random("COR-310/fix/<seed>")`) chooses which worker plays which role and the order of the deploys. In
(e) the worker of zone b is always m5 (a machine's zone is read when its daemon starts); the seed swaps m4 and m6.

This is more than 60 minutes of cluster time (about 70, from the shake-out). Nothing is cut.

Learned in the shake-out, harness only: the machine image has no `mkfs.ext4`, so the volume script formats the
loop device it has just made from the host; the check waits for all three voters before it starts.

## Fixtures and what must hold

A **window** starts when the setup is done (every pod on its machine, every volume request answered). It lasts at
least 10 s (2 x `idle_after`), and up to 30 s while a machine with an `idle_since` has not had its event. Samples
of the first 2 s are not judged (the idle pass runs every 1.25 s and 1 s after a change); they are counted.

- (a) `a1`: each of m4, m5, m6 holds two 1-core pods. By the oracle every single worker is removable and no two
  are. At most one machine has an `idle_since` in every sample; at the end exactly one is reported. Then that
  machine is drained and removed. `a2`: the other two are never reported. Then it joins again.
- (b) one 1-core pod per worker. By the oracle every two are removable and the three are not. Never three; at the
  end exactly two reported.
- (c) over the whole run, no controller has an `idle_since` in any sample and no `machine.idle` names one.
- (d) `d1`: worker W holds only a retained local volume (its app was removed), the other workers are empty. W is
  never reported, the two others are (so the idle pass runs on this state). `d2`, positive control: the volume is
  deleted and W is reported.
- (e) W1 (zone a) holds the pod with the disk (1 core). W2 (zone b) holds a small pinned pod and has 3 cores
  free. W3 (zone a) holds a small pinned pod and a pinned filler that leaves 0.5 core. `e1`: no machine is
  reported. By the oracle W1 would be removable if the zone were ignored, and is not with it. `e2`: the filler is
  removed; exactly W1 is reported.
- (f) **cannot be made**: a machine reports the architecture its `nca` binary was built for
  (`daemon/src/machine/facts.rs`, `std::env::consts::ARCH`), only amd64 machines exist here, and no emulation may
  be set up. Not observed. Run once, and reported only as what the product knows: an app with an image whose
  registry index names arm64 only stays pending on these machines, with the reason it gives.

## Random phase

Cluster: m1 to m7 (workers m4 to m7). Seed `random.Random("COR-310/random/<seed>")`, seeds 1 to 20. Each seed:
random zone (a or b) per worker (their daemons restart to read it); each controller filled by a pinned pod until
0, 0.5, 1.5 cores or everything is free; per worker: empty, or only a retained local volume, or 1 to 3 apps of
0.25 to 2 cores and 32 MiB to 1 GiB, each one of: plain (`pool=work`), wide (may also go to a controller), with an
external disk, with a local volume, pinned to its machine. The window and the judging are as above.

The oracle (`oracle.py`, from the record's sentences only): a set of machines is removable when it holds no
controller, no machine of it holds a local persistent volume, and every pod on it can be given to an eligible
machine outside it with enough CPU and memory left, the labels the pod requires and, for a pod with an external
disk, the disk's zone. It searches every assignment (the daemon places greedily, so the oracle allows at least
what the daemon does).

Judged: the `idle_since` set of every judged sample of the window; every `machine.idle` of the run, against the
first sample after it; every sample of the run whose state did not change for 2.5 s. A seed counts for sentence
10 when at the end of its window some machine is reported (both observables).

## Negative control

`per-machine.patch`: `removable_set` judges each candidate alone, against all other machines. Fixture (a) only,
the same seeds and the same check, on its own new cluster of m1 to m6. It must report two or more machines in
`a1`.

## Rules of the run

- A call answered `503` that names no leader is sent again for up to 30 s, and counted.
- The counted run starts at a 1-minute load below 12, waiting up to 30 minutes. The record names no bound in time.
- A shake-out with one seed per part runs first and is not counted.

## Second attempt, fixed before it ran

The scheduler changed (how a machine's room is measured, and machines with negative room), so fixtures (a) to (e),
the random phase and the control of (a) run again, on GitHub runners. Fixtures, seeds, windows, the oracle, the
analysis and the control patch are unchanged. Harness changes:

- `check.py` takes `--first`: seeds 1 to 10 and 11 to 20 run as two runs on their own clusters (a runner step ends
  after 45 minutes). A seed's roles and random plan depend on its number only, so they are the earlier ones. The
  random phase of each run follows its fixtures, as before. Sentence 10 is counted over both runs together.
- `run.sh` takes `FIRST COUNT`, asks for free space on `C:` only where `/mnt/c` exists, and records the
  `wg could not configure` count of m1.
- Each machine container may use 4 CPUs and 3 GiB as before, but the host is a runner with 4 CPUs.
- Fixture (f) is not in this check: see [`f_expectations.md`](f_expectations.md).
