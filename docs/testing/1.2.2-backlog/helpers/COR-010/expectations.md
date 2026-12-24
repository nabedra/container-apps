# COR-010 expectations (fixed before the run)

Record: "Join enrols a machine through any controller". Binary `nca-acee3f27` (sha256 starts `70f0b1ce`), by path.

## Reading of the record (written before the run)

| The record says | Read here as |
|---|---|
| "simulated cluster of 5 nodes, 20 seeds" | Run on the live fixture instead (decided for this run): 20 seeds, each a new 5-machine cluster on the fleet `m1`..`m5`; the seed drives which container is node 1..5, the role and `--ingress` of nodes 4 and 5, which controller each of nodes 4 and 5 joins through, and a 0 to 2 s pause before each join. Seeds are the integers 1 to 20 (`random.Random(seed)`). |
| "live cluster of 3 machines" | One run, no random choice, on `m1`, `m2`, `m3` as nodes 1, 2, 3. |
| `sudo nca join --peer ADDR --token-stdin [--ingress]` | `nca join --peer ADDR:7400 --token-stdin --advertise IP:7400 [--ingress]` as root in the machine container. `--advertise` is what `live`'s fixtures always pass; the address of a machine is its container address. |
| "valid worker join token (`join-as-worker`, from `cluster.machines.invite()`)" | `nca machine invite --role worker` (README, SEC-004 row). |
| "machine 2 ... through machine 1 with --ingress, then machine 3 through a controller that is not the leader (a standby or another voter)" | Not covered by the reading tables: a worker is not a join peer, so the controller that is not the leader must be machine 2. Machine 2 therefore joins with a **controller** token (`nca machine invite --role controller`); machine 3 joins with a worker token through machine 2. Machine 2 is a standby at that time (3 machines enrolled: voters 1, standby 1; a third enrolled machine makes the leader promote it). |
| "`nca machines`" | `nca --json machines` (list of machines) and `GET /v3/machines`. |
| "address, architecture and daemon version equal what the machine itself reports (ip addr, uname, `nca version`)" | `address` equals `<inet address of eth0 of the container>:7400`; `architecture` equals `uname -m` mapped `x86_64` to `amd64` and `aarch64` to `arm64` (the mapping is not in the tables); `daemon_version` equals the version printed by `nca version` on that machine (`nca X.Y.Z (admin API v3)`, field 2). |
| "reachable" | `state == "active"`, `last_seen` within 15 s of the read, and a TCP connection from the host to `address` opens within 3 s. The v3 machine has no `reachable` member (README: v2 `Machine.status` becomes `state`). |
| "measured resources (capacity, allocatable, allocated and available)" | `Machine.resources` of `GET /v3/machines` (COR-304 row). |
| "pod ready" | the pod of the app in `GET /v3/apps/ID/pods` has `state == "ready"` and `ready` true, and `machine_id` is the new machine; the container of the pod is up in the inner Docker of that machine. |
| "filler apps leave less available CPU or memory than the test pod requests" | The test pod requests 1.0 CPU and 256 MiB (`reserved_cpu`, `reserved_memory`). A machine allocates at most 1.75 CPU. Before each join, every enrolled machine has `resources.available.cpu` below 1.0. A machine that holds no pod yet gets a pinned filler app (1.0 CPU, 256 MiB, `requires cor010=<node>` on a label this check sets); a machine that holds the test pod of its own join is full without one. |
| Release 1.2.3 usage rows, prices | Not part of this record. |

Part not covered by any table: the order in which the test app is declared. Here the app is declared before the join (its pod waits with no machine), and the 60 s run from the moment the join command returns.

## Expectations

For every join (node k, k = 2..5; machine = the container that plays node k):

- E1 Before the join the machine is absent: no row of `nca machines` has its address and the list has k-1 rows; `nca status` on it says `initialised` false.
- E2 Before the join every enrolled machine is full: `available.cpu` below 1.0 on each. The test app `t-k` (`scale=1`, 1.0 CPU) is declared before the join and its pod is `pending` with no machine.
- E3 `nca join` exits 0, and the wall time from start to return is at most 30 s.
- E4 Right after the return, the machine is listed with `state` `active`, reachable as defined above.
- E5 Its `address`, `architecture` and `daemon_version` equal what the machine reports.
- E6 `role` equals the token role; `ingress` is true when `--ingress` was given and false when not. Machine 2: true. Machine 3: false.
- E7 `resources` has `capacity`, `allocatable`, `allocated`, `available` with `cpu`, `memory`, `disk`; `allocatable` is not above `capacity`; `available` equals `allocatable` minus `allocated` per member; `allocated` is 0 for cpu and memory, or exactly the reservation of the test pod (1.0 CPU, 268,435,456 bytes) when the scheduler already placed the pod on the machine at the first read. Also read, not judged: `capacity.cpu` against the CPU quota of the container (`cpu.max`) and `capacity.memory` against `memory.max`.
- E8 The pod of `t-k` is `ready` on the new machine within 60 s after the join returned, and its container is up in that machine's inner Docker.
- E9 The kind of machine the join went through is read before the join from `raft_role` (`leader`, `follower` = voter, `learner` = standby) and from `nca status` of that machine (`voter`, `standby`), and written into the result. Machine 2 joins through machine 1 (the leader); machine 3 through a controller that is not the leader.

Per seed: the five joins E1 to E9 for nodes 2 to 5 hold, and the cluster ends with 5 machines `active`.

Bounds: the 30 s and 60 s are applied as written, with the load beside them. Before each counted part the load average (1 min) is waited down to below 8, every 30 s for up to 30 minutes; `uptime` is recorded at the start and the end of each part. A part that misses a bound in time is not run again for that.

The record names no negative control. None is run. The wait of the pod in `pending` before the join (E2) is the check that the test pod fits no earlier machine.

Extra probe (not a sentence of the record, from its specification): at the end of the live run of 3 machines, a join of machine 4 through the worker machine 3 is refused (non-zero exit, and machine 4 is not listed).
