# COR-013 expectations, fixed before the first run

Readings (the README table has no row for this record):
- `cluster.machines.label(id, {k: v})` is the SDK call, `nca machine label ID k=v` the command; the delete of the
  record (`{k: None}`) is `k-` on the command line. Route `POST /v3/machines/{id}:label`.
- "status" of a machine is the field `state`. "role" is `role`, "`ingress` flag" is `ingress`.
- `nca machine get` is `nca --json machine get <id>` run on each machine (it reads the local daemon). The label
  filter is `machines.list(labels=...)` and `nca machines --label K=V`.
- "machine 2" is machine ID `0000000000000002` (container m2). "Through each of the 3 machines" is the three
  controllers m1, m2, m3 (separate endpoints; the leader is recorded).
- An ingress machine's label set always contains `ingress=true` (daemon/src/state/machines.rs:301). It counts as a
  label "set at join" and stays in every expected set of m2.
- The simulated cluster (3 nodes x 20 seeds) is run on this live cluster (INPROCESS rule). Seeds 1..20.

Live part (3 machines, real pods):
- m1 init (ingress); m2 joined as controller with `--ingress`; m3 joined as controller. Invite labels exist for
  workers only, and a worker's socket refuses `nca machine get`, so no machine can have join labels and be read
  through its own CLI: the label set at join is `ingress=true` only. Setup label calls (not steps), before the
  baseline: m1 `zone=c`; m2 `pin=m2`, `rack=r2`; m3 `zone=c`, `tier=web`.
- Apps `lab-pin` (scale 2, `requires pin=m2`, so both pods run on m2) and `lab-all` (scale 3, no requires),
  busybox image, a shell loop that exits at once on SIGTERM.
- Baseline label set of m2 on each of the 3 machines before step 1: {ingress=true, pin=m2, rack=r2} (the set at
  join plus the setup).
- Steps on m2 (write interface in brackets): 1 zone=a [CLI], 2 tier=db [SDK], 3 zone=b [CLI], 4 delete tier
  [SDK, `{tier: None}`]. Expected m2 label set after the step: 1 baseline+zone=a; 2 baseline+zone=a,tier=db;
  3 baseline+zone=b,tier=db; 4 baseline+zone=b. m1 and m3 keep their label sets in every step.
- After each step, with no wait, a read through each of m1, m2, m3 shows exactly that set, by four reads each:
  `nca machine get`, `machines.get`, `nca machines` (all machines), `machines.list()` (all machines).
- Filters after each step through each machine, CLI and SDK: zone=a, zone=b, tier=db, rack=r2 and zone=b with
  tier=db; each returns exactly the machines the model says. Required by the record: zone=a returns exactly {m2}
  after step 1 and nothing after step 3.
- Unchanged after each step: m2 `state`, `role`, `ingress`, `address`, `zone`, `cloud`, `instance_id`,
  `instance_type`, `architecture`, `daemon_version` (equal to baseline); all 3 machines `active`.
- No pod moves or restarts: the inner Docker of each machine lists the same container IDs with the same
  `StartedAt`, `RestartCount`, `Pid` and status after every step as before step 1; the API's pods of m2 and of both
  apps keep id, state, generation and machine; the Docker event streams of the 3 machines hold 0 container
  lifecycle events (create, start, die, kill, stop, restart, destroy, oom, pause, unpause) from before step 1 to
  the end.

Seeds 1..20 (random.Random(seed), draw order in check.py):
- Pre-state of m2 (random zone/tier values other than `a`, 0..3 extra labels), of m1 and m3 (zone in none, c, d, b;
  tier none, web, db; 0..2 extras), set by label calls before the baseline read.
- Four steps as above, but each step's interface (SDK or CLI) and the endpoint it is sent through (m1, m2 or m3)
  are drawn, and the order of the three reading machines and sequential or parallel reads are drawn.
- Same exact-set, filter, unchanged-field and pod checks after each step; model = baseline + changes. The same
  Docker event streams and container snapshots run through all 20 seeds.

Negative control: `label-replaces-set.patch` makes `:label` replace the whole label set with the request's keys. The
same script must fail the "every other label unchanged" checks of steps 2 to 4 (and the join labels at step 1).

Not tested: nothing about usage rows, prices or costs is in this record.
