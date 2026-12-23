# 1.2.5: pods in 200 ms, rollouts at once

Asked for by the owner on 2026-12-22, to be part of 1.2.5 before its release. Records: VFAST-001, 002, 003 and 005 in [speed.csv](../../docs/testing/1.2.5/daemon/rubrics/speed.csv), and COR-210 as changed there. Integration branch: `perf/125`, cut from `release/1.2.5` at `5b6b96b6`. File names and lines are of that commit.

It serves "My app is ready within 1 second of the deploy when a machine has room and already holds the image" and "I deploy with one call and wait until the app is ready."

## Where the time goes today

Measured on one machine, on the laptop with other clusters running, small samples: sizes, not evidence.

| What | Today |
|---|---|
| Rollout of 4 replicas: new pods ready at | 2.2, 15.8, 28.0 and 39.7 s |
| Deploy to Ready, empty cluster / with 1,000 idle apps | 0.5 to 1.3 s / 1.5 to 2.2 s |
| Deploy call, median, empty / 1,000 idle apps | 9 ms / 30 ms |
| Idle CPU of the daemon, empty / 1,000 idle apps | 1.9% / 10.8% of a core |
| Memory of the daemon, empty / 1,000 idle apps | 70 MB / 177 MB |
| Disk syncs by `nca` for one pod start | about 27 |
| Programs `nca` starts for one pod start | 21 |

From "the machine knows about the pod" to the first HTTP answer, nginx, median of 10:

| Way of starting it | Time |
|---|---|
| Today: create, start, 0.25 CPU from the first instant | 373 ms |
| No CPU limit until the pod is ready | 295 ms |
| and joining a network sandbox that is ready, `nca` plugs the cable | 184 ms |
| and `crun` in place of `runc` | 136 ms |
| Container created in advance as well | 96 ms |

`nca`'s own work, before and after those, adds 100 ms or more.

## Rules for every package

- **Mixed versions.** A cluster moves from 1.2.4 to 1.2.5 one machine at a time while apps run and deploys go on. Both versions apply the same Raft entries and must reach the same state. No package changes a stored format, a Raft command, how a command is applied, or a message between machines. If one cannot do without it, its implementer stops and says so before writing it.
- **Running pods stay.** A daemon that was just updated adopts the containers the older version made. It never restarts one to give it the new shape.
- **Ready keeps its meaning.** A pod is Ready after a TCP connect to its port, or its declared check, succeeded.
- **Nothing in advance for an app that is not deployed.** No generic pool of containers or sandboxes, and no paused copies.
- **No new cap** on machines, apps or pods.
- No new word for the user to learn: no new option, command or field unless this plan names it.

## Packages

### A. Rollouts replace every pod that fits at once

`scheduler/mod.rs` (`AtMostOneSurge`), `reconciler/rollout.rs`, `state/rollout.rs`.

- A new pod is placed for every old one, as far as machines and quotas have room. The rest follow as old pods leave.
- An old pod leaves only when its own replacement is ready and has stayed healthy for 10 s. The holds overlap.
- When nothing fits, one pod counts as missing, as today: a rollout never makes MachineScale ask for a machine per replica.
- A failed rollout retires nothing more. The first new pod that crash-loops or misses the deadline fails it.
- Apps with a persistent volume keep stop-then-start, one slot at a time. The next slot waits until the new pod of the last one gets traffic. Before, it waited only until that pod was ready, which is 10 s earlier, and with 3 slots two of them served nothing for 20 s (found by the check of COR-210, PR #609). Such a rollout gets longer by about 10 s for each slot. The fix is written on `fix/stateful-rollout-waits-for-traffic`. It changes what `apply` stores, so it needs the same gate as `AllocateSurge`: with one machine on 1.2.4 left, both the stored rows and the order of the slots stay as they are today.
- The limit of one extra pod is also part of how `Allocate` is applied (`state/alloc.rs:699`), on every voter. A new Raft command, `AllocateSurge`, places an extra pod without it. The leader uses it only when every machine runs 1.2.5 or newer, by the same gate as the link commands. Until then a rollout goes one pod at a time.
- After a failed rollout the new pod that failed stays, so that its logs can be read. The other new pods that are not ready are removed.

### B. The leader keeps the cluster in memory

`state/read.rs` (`snapshot`, `autoscaling_inputs`), `state/mod.rs`, and the callers in the scheduler, reconciler, rollout, drain, shortage and autoscaler.

- One shared, read-only copy, brought up to date with what each committed batch changed. A pass costs what changed, not what exists.
- SQLite stays the truth. The copy is built from it at start and after a snapshot install, and is never ahead of what is committed.
- `publish()` stops re-reading its flags after every batch.

### C. A pod starts in the time Docker needs

`machine/reconciler.rs`, `docker.rs`, and the pod's network.

- The CPU limit is applied when the pod becomes ready. Until then it may use free CPU. A pod that never becomes ready gets the limit at the latest after its startup deadline. The memory limit holds from the first instant.
- `nca` connects the pod to the network itself where that is faster than Docker's bridge.
- `runc` stays. `crun` was measured again on 2026-12-22 once `nca` gave the pod its network: median 241 ms against 238 ms with `runc` (n = 45 each, load 4 to 8, order rotated). The gain in the table above came with Docker's own network setup and is gone, so a second runtime to install and update buys nothing.
- A pod's network prepared while Docker creates the container is left out: built on `perf/start2` and measured on 2026-12-22 on a quiet GitHub runner (4 CPUs, busybox, n = 48 each, builds alternated). One more pod is ready 123 ms after the call without it (highest 143) and 119 ms with it; a first deploy 130 ms (highest 150) and 126 ms. Four milliseconds do not pay for 300 more lines.
- Containers created in advance are left out: a container's labels and environment cannot change after it is made, and they hold what is known only when a pod is placed.

### D. No registry lookup in the scheduler

`scheduler/mod.rs` (`digests`), `api/v2/batch.rs` (`resolve`). The first reading of the code was wrong: a deploy turns every tag into a digest before it is stored, so a slow registry fails its own deploy call and reaches no other app. The lookup inside the scheduler serves only declarations from before 1.2.4 and is deleted. A deploy with several images asks for them at the same time.

### E. No waiting between two steps

`leader.rs`, `machine/view.rs`, `state/dispatch.rs`, `machine/status.rs`, `machine/health.rs`. Every step of a start is woken by the one before it. A pod that becomes ready, or stops being ready, reaches the DNS and ingress of the other machines at once, not with the next 1 s refresh.

### F. Fewer disk syncs

`raft/log.rs`, `raft/sm.rs`, `state/mod.rs` (the apply loop). The branch `start/tail`, plus a sync of the directory after both renames of `snapshot.db`. One SQLite transaction per batch of committed entries, not one per entry. What a client was told is committed survives a power loss.

### G. Programs become function calls

`net/`. `ip`, `nft` and `nsenter` on the path of a pod start and of a view change become netlink messages, the interface those programs use themselves. `wg` is left to [the plan for it](../wireguard-netlink.md), which can use the same module.

### I. A container that dies is noticed at once

`docker.rs`, `machine/reconciler.rs`. After C and E are in. A machine finds out that a container died when its view changes or at its 5 s look, so an app reads `ready` for up to 4 s after its pod was killed (found by the check of COR-211, PR #608). The machine follows Docker's event stream and looks at a container the moment it exits, and puts the pods' bridge back the moment a `docker system prune` removes its network. The 5 s look stays, for events lost while the stream was down.

### H. Delete what is dead

After the rest is in. `#![allow(dead_code, unused)]` leaves `lib.rs` with what it hides, and the switches for clusters older than 1.2.4 leave `state/`. A switch that a 1.2.4 cluster can still be waiting on stays.
