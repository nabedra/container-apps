# REC-018: the bound, from the source, before any run

Source commit `e7c08286` (the binary `~/nca123/rel/nca-e7c08286`, sha256 `86862742...`). Lines are those of that commit.

The record: "stops and removes that container within the view poll timeout plus the reconcile interval plus the 30 s stop
grace after the machine is up and reaches a voter".

| Term | Value | Where |
|---|---|---|
| view poll timeout | 30 s | `NodeConfig.view_poll_timeout`, `daemon/src/lib.rs:290`, default `Duration::from_secs(30)` at `lib.rs:402`. A voter holds an ordinary view poll for this long when nothing changed (`daemon/src/api/peer.rs:491`) and answers it earlier when the view changes. The machine's own client gives up on a poll after this plus 15 s (`daemon/src/machine/view.rs:1799`), then tries another voter after a backoff of 250 ms times 2^min(failures,5), at most 8 s (`view.rs:1898`). A machine whose daemon has just started asks with `confirm=1`, which a voter answers at once after a read barrier (`peer.rs:473-489`, `view.rs:1787-1794`). |
| reconcile interval | 5 s | The machine's own loop is `machine::reconciler::run`: "on every view change and every `machine_reconcile_interval`" (`daemon/src/machine/reconciler.rs:1763`, the sleep at `:1775`). `machine_reconcile_interval` is 5 s (`lib.rs:295`, default at `lib.rs:406`). The other interval of that name, `reconcile_interval` (1 s, `lib.rs:405`), drives the leader's reconcilers (`daemon/src/reconciler/mod.rs:296`, `:463`), not the machine's, so 5 s is taken: the longer of the two. |
| stop grace | 30 s | `NodeConfig.stop_grace`, `lib.rs:313`, default 30 s at `lib.rs:417`; the pod's own `stop_timeout` (default 30 000 ms, `daemon/src/v2/wire.rs:159-161`) is pinned on the container as `nca.lifecycle` (`grace_period`) and read back by `lifecycle_of` (`reconciler.rs:900-914`). `stop_container` sends SIGTERM and waits the grace (`runtime.stop(id, stop_grace)`, `reconciler.rs:1349`), then removes the container (`:1362`). |

What removes the stale copy: `plan` step 1 (`reconciler.rs:297-337`) emits `Action::Remove` for every workload container (label
`nca.alloc`) whose allocation (instance, generation, `allocated_at`) the view does not list as active.

**Bound = 30 s + 5 s + 30 s = 65 s.**

The clock starts at the end of the cut ("after the machine is up and reaches a voter"): for the cut it is the moment the last
iptables rule is removed (`LIFT_END` of `rec018-cut.sh`), for the stopped machine the moment `docker start` of its machine
container returns. It is also reported from the first answered poll (`nca status`: `view_age_ms` is the time since a voter last
answered, `daemon/src/machine/view.rs:1568`; the answer is at sample time minus `view_age_ms`) and from the view change
(`view_cursor` of `nca status` changes). From the first answered poll the same bound minus the poll timeout is 35 s; this is
reported, not judged.

The second sentence, "within 5 s of its view changing": the view changes when `view_cursor` of `nca status` of m3 first differs
from the cursor it held at the heal. The DNS answers, the upstream file of the proxy (`/var/lib/nca/caddy/upstreams/hosts`) and
the answers of a request through the proxy must list no stale address later than 5 s after that moment.
