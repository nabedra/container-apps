# COR-044 expectations (written before the first run, not changed afterwards)

Record (frozen text): "Placement honours every reserved resource". Spec: a pod is placed only on an eligible machine whose
available CPU, memory and disk each cover what it needs (`PodSpec.cpu`, `PodSpec.memory`, and for disk the declared `size`
of its local volumes: ephemeral volumes and persistent volumes with no volume handler); when exactly one machine has room in
the dimension the pod needs, it lands there whatever spread and pack would prefer; room freed by a removed pod is available
to the next placement; a pod never lands on a machine short of any one of the three dimensions, even when the other two are
free.

## Readings (names only, no number changes)

| Record | Read as | Source |
|---|---|---|
| `PodSpec.cpu`, `PodSpec.memory` | `reserved_cpu`, `reserved_memory` of an `App` | the table of `README.md` |
| a persistent volume with no volume handler, "a local persistent volume" | `Volume(type="local", size=..., retain=False)`, daemon side `VolumeType::Persistent` with the `local` driver and scope `Pod` | the table of `README.md` (row "persistent volume that is local to a machine") |
| "a filler app with `scale=2`" | `App(..., scale=2)` | the table (flat fields) |
| "removing the filler app" | `cluster.apps.remove(id)` | v3 |
| "3 machines" in the live part | the live cluster has 4 machines (3 controllers and a worker). Three of them (m1, m3, m4) carry the machine label `cor044=on`, and every app of the check has `requires={"cor044": "on"}`, so the scheduler sees 3 machines | no table covers this: the reading is mine, written here |
| "Simulated cluster on the I/O-free scheduler core" | `scheduler::schedule` over a hand-built `ClusterSnapshot`, in a test module added to a scratch copy of the tree (never to the repository) | the brief |
| "removing the filler app lets the next such pod land on a machine that held a filler pod" | the volume of the disk filler has `retain=False`: a retained volume of a removed app keeps its disk reserved on its machine by design (`scheduler/mod.rs`, volumes of removed apps included), so with `retain=True` the room would not be freed by removing the app | `daemon/src/scheduler/mod.rs` `Index::build`, comment on `volume_home_disk` |

## Part S: scheduler core (laptop, scratch tree at 73ec2a73, `core/cor044_placement.rs`)

Seeds 1..=1000 (the number in the record), each seed drawn by its own xorshift generator from the seed. Each seed runs:

S1 One random case: 3 machines with random allocatable CPU, memory and disk (some controllers with a handler reserve, about 20 %
   of the machines not eligible: `cordoned`, `draining`, `leaving`, unreachable, not joined or in `not_alive`), 0 to 4 existing
   pods per machine with random requests (some machines overcommitted), 1 to 6 pending pods of 1 to 4 replicas with random cpu,
   memory and volumes of the five kinds (ephemeral, local persistent, persistent of a volume handler, shared, memory), some
   pods with ordinal 0 already placed. `schedule()` runs once. An oracle written in the test, not using the scheduler's code,
   replays the commands in order and requires for each: the machine is eligible, the instance is pending (no row of it on a machine that keeps its pods; a row on a draining or leaving machine
   leaves it pending, the move copy of a drain) and placed once, and
   `used + need <= available` in CPU, in memory and (when the pod's counted disk is more than 0) in disk, where counted disk is
   the sum of the sizes of its ephemeral volumes and of its persistent volumes of the local driver (nothing for shared,
   memory or handler volumes). Violations: 0 expected.
S2 For each of CPU, memory and disk (three scenarios), a cluster of 3 eligible machines with differing available values where
   only machine X has room in that dimension, the other two machines Y and Z being short by 1 unit or more in that dimension
   and having room in the other two (exact fit included: free equal to the request in a seed in about 40 % of the cases). The
   pod has 2 replicas and ordinal 0 is already on X, so spread prefers Y and Z. Expected: exactly one `Allocate`, for ordinal 1,
   on X.
S3 The same scenario with X short by exactly 1 unit as well: expected no `Allocate` at all (no machine is short in only one
   dimension: the pod never lands short of one dimension while the other two are free).
S4 Room freed: from S2 after ordinal 1 is placed on X, the filler pod of Z is removed (its rows and its declaration) and a new
   pod of the same size is pending. Expected: exactly one `Allocate`, on Z (Y is still short, X is full in that dimension).
Self test: the oracle is run on three hand-made over-full placements (one per dimension) and on one that fits; it must flag the
three and accept the fourth, so that a pass is not vacuous.

Part S passes when all 1000 seeds have 0 violations in S1 and S2, S3 and S4 hold in the three dimensions of every seed
(3 x 3 x 1000 checks), and the self test holds.

## Part L: live cluster (the counted run on a runner when RUNNER.md holds; `live_check.py`)

Sizing from what the machines report, never from fixed numbers. For each dimension in the order memory, CPU, disk:

L0 Read `available` of the 3 labelled machines (m1, m3, m4) through `machines.list()`. Let f1 <= f2 <= f3 be the values in the
   dimension. Request F = T = f1 - margin (margin = 1 % of f1, at least 1 unit; CPU in millicores). The check needs
   f3 < 2 * (f1 - margin) so that (a) a filler pod fits any machine, (b) a filler machine is left with less than T and (c) the
   machine without filler cannot take a second pod of T. If that does not hold, the run stops with `cannot size` (a fault of
   the harness, not of the product). The other two dimensions of every pod are small: 0.05 core, 16 MiB, no volume.
L1 Filler app `scale=2` (F in the dimension). Expected: the 2 pods placed on 2 different machines of the 3 (spread within an
   app), both ready.
L2 `available` read again: the 2 filler machines each have less than T free in the dimension and at least the test pod's small
   requests in the other two; the third machine has at least T free. (The premise of "exactly one machine has room".)
L3 Test app (1 pod, T in the dimension). Expected: ready, on the third machine, and its container running in that machine's
   Docker. (Pack would prefer a fuller filler machine; this is the "whatever the pack rule prefers" sentence.)
L4 Second test app (1 pod, T). Expected: while the filler app and the first test app exist, its pod stays `pending` with no
   machine for the whole of a 30 s dwell (read every 2 s). It is not a judged time: it shows that no machine short in the
   dimension takes it, the third machine being full for it and the two filler machines short.
L5 Remove the filler app. Expected: the second test pod gets a machine, which is one of the 2 that held a filler pod (not the
   third machine), and becomes ready (waits are 5 minutes at most and judge nothing).
L6 Remove both test apps; wait until `available` of the 3 machines is back to the value read in L0 (so the next dimension starts
   from the same state); the apps are gone.
Part L passes when L1, L2, L3, L4 and L5 hold in all three dimensions.

A run on a runner whose machines report values that fail the sizing condition of L0 is not passed or failed: it is a fault of
the harness and is said so.

## Negative control (laptop, `mut-COR-044`)

`helpers/COR-044/ignore-disk-size.patch`: `state::machines::local_volume_size` returns size 0, so neither the scheduler nor the
apply-side check counts the declared size of a local volume (a build that ignores the disk size). Same check, same commands, on
the mutant: Part S with the mutated scratch tree and Part L on a cluster of the mutant binary. Expected: the memory and CPU
parts pass; the disk parts fail: S1 reports disk violations, S2, S3 and S4 of disk fail in the way the record names (the pod is
placed onto the machine that is full in disk), and L3 (disk) places the test pod on a machine that holds a filler pod.
