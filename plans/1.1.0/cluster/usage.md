# Usage and costs (planned)

Part of [cluster](../cluster.md).

Labels: [app](app.md) · [crons](crons.md) · [machines](machines.md)

The daemon measures how much CPU, memory and disk each app, cron and machine holds and uses. You declare prices per core-hour, GiB-hour and GiB-month. Costs are usage multiplied by prices, grouped by any label.

Two rules shape the design:

- **Measure exactly, store coarsely.** Every 5 minutes each machine adds the exact elapsed milliseconds to one row per day. Nothing is sampled per millisecond and nothing is stored per millisecond, but no time is rounded away.
- **Usage is stored; cost is computed.** Usage rows are facts. Prices change, so costs are computed on read from the usage rows and the current price sheet, never stored. Changing a price re-prices history; pass `prices=` to try a sheet without deploying it.

## What is measured

| Quantity | Source | Accuracy |
|---|---|---|
| Reserved CPU and memory | `PodSpec.cpu` / `memory`, from the moment a pod is placed on a machine until it stops | Exact (ms) |
| Used CPU | cgroup `cpu.stat` `usage_usec`, a running counter | Exact (µs) |
| Used memory | cgroup `memory.current`, sampled every 15 s and averaged over the interval | Approximate |
| Burst CPU and memory | Per 5-minute interval, usage above the reservation (only possible with `max_cpu` / `max_memory`) | Exact for CPU, approximate for memory |
| Disk | Persistent and shared volumes: declared `size`, or measured bytes if no size is set. Charged while the volume exists, including while the app is stopped | Exact for declared size |
| Machine capacity | Measured allocatable CPU/memory of each enrolled worker ([machines](machines.md)), from enrollment until it leaves | Exact (ms) |

- Time starts when a pod is placed on a machine, not when it becomes ready: image pulls, startup and draining all hold capacity. Pending pods cost nothing.
- Idle capacity is machine capacity minus everything reserved on it. It is reported as its own row per machine, so oversized machines and slow scale-down show up as cost.
- Elapsed time uses the machine's monotonic clock. Day boundaries use wall-clock UTC. Precision across machines is limited by clock synchronization (typically 1–10 ms with NTP).

## Labels

Costs are grouped by labels; there is no separate tag concept.

- `App` and `Cron` take `labels`. Machines get theirs from their join token (`machines.invite(labels=...)`) or `machines.label()`. Volumes are charged to the app that mounts them and carry its labels.
- Each usage row stores a copy of the labels that applied while it accumulated. Changing a label starts a new row for the rest of the day, so relabeling never changes past costs.
- Changing labels never restarts pods (`Change.requires_rollout` is `False`).
- Rows carry two label sets: the workload's (`team`, `customer`, `env`, ...) and the machine's (`tier`, `capacity_type`, ...). Reports group by either; prices match on machine labels.

## How it is stored

```mermaid
flowchart LR
    C[cgroups and pod events] -->|every 5 min, and on pod stop| W[(worker usage.db<br/>SQLite)]
    W -->|cumulative day totals| L[leader]
    L -->|one Raft entry per tick| R[Raft log]
    R -->|apply| D[(controller usage.db<br/>SQLite, on every controller)]
    D --> Q[usage.query / usage.costs]
```

**On each worker.** The daemon keeps a local SQLite file next to its state directory (`usage.db`). Every 5 minutes, and immediately when a pod stops, it settles: for each running pod it computes the exact milliseconds since the last settle and adds `quantity × ms` to that day's row. The row stays open until 00:00 UTC; a settle that crosses midnight is split at the boundary. A row is keyed by:

```text
(day, kind, resource_id, machine_id, labels, machine_labels)     -- kind: app | cron | volume | machine
```

Labels are stored as canonical JSON (sorted keys) so the same label set always produces the same key.

so a day has one row per app per machine, not one per pod. With 50 apps on 20 machines that is at most about 1,000 rows a day.

**On the controllers.** After each settle, the worker sends its rows for the current day (and the previous day, until it is acknowledged) to the leader as cumulative totals with an increasing sequence number. Because totals are cumulative, a duplicate or retried report is harmless: the leader keeps the highest sequence per machine. The leader batches all reports it received in a tick into one Raft entry (about 288 entries a day, regardless of cluster size). Every controller applies those entries to its own `usage.db`, so all controllers hold the same copy and any of them can answer queries. Raft snapshots and backups include `usage.db`.

**Schema.**

```sql
CREATE TABLE usage_days (
    day                     TEXT    NOT NULL,   -- 'YYYY-MM-DD', UTC
    kind                    TEXT    NOT NULL,   -- app | cron | volume | machine
    resource_id             TEXT    NOT NULL,   -- app ID, cron ID, volume name or machine ID
    machine_id              TEXT    NOT NULL,
    labels                  TEXT    NOT NULL,   -- JSON, workload labels at the time
    machine_labels          TEXT    NOT NULL,   -- JSON, machine labels at the time
    pod_ms                  INTEGER NOT NULL DEFAULT 0,
    cpu_reserved_core_ms    INTEGER NOT NULL DEFAULT 0,  -- machine rows: capacity
    cpu_used_core_ms        INTEGER NOT NULL DEFAULT 0,
    cpu_burst_core_ms       INTEGER NOT NULL DEFAULT 0,
    memory_reserved_mib_ms  INTEGER NOT NULL DEFAULT 0,  -- machine rows: capacity
    memory_used_mib_ms      INTEGER NOT NULL DEFAULT 0,
    memory_burst_mib_ms     INTEGER NOT NULL DEFAULT 0,
    disk_mib_ms             INTEGER NOT NULL DEFAULT 0,
    updated_at_ms           INTEGER NOT NULL,
    PRIMARY KEY (day, kind, resource_id, machine_id, labels, machine_labels)
);
```

Quantities are integers in core-ms and MiB-ms. Byte-ms would overflow 64 bits within a year for a 512 MiB pod; MiB-ms does not overflow for any realistic cluster.

**Retention.** Rows are kept for 400 days (daemon configuration), then deleted. Export them before then if you need them longer.

**Loss.** A worker that dies loses at most its last unsent 5 minutes of *used* CPU and memory. Reserved usage for that gap is filled in by the leader from placement state, up to the time the pod is marked stopped.

## `PriceSheet`

One per cluster, declared like any other resource. Prices are decimal strings in a single currency, per hour (or per month for disk, where a month is 730 hours).

```python
PriceSheet(
    *,
    currency: str = "USD",                   # optional; ISO 4217
    rules: Sequence[Price],
    basis: Literal["reserved", "used", "reserved+burst"] = "reserved+burst", # optional
)

Price(
    *,
    match: Mapping[str, str] | None = None, # optional; machine labels; None or {} = default rule
    cpu_core_hour: str = "0",                # optional; decimal string
    memory_gib_hour: str = "0",              # optional
    disk_gib_month: str = "0",               # optional
)
```

- A row's price is the first rule, in order, whose `match` labels are all present on the row's machine. A sheet must end with a default rule (`match` empty), so every row has a price.
- `basis` decides which quantities are charged: `reserved` charges what pods reserve; `used` charges what they actually used; `reserved+burst` charges the reservation plus anything used above it. Idle capacity rows are always priced on capacity minus reservations.
- Money is computed with exact decimals and rounded once, per returned row, to the currency's minor unit.

```python
cluster.prices.deploy(PriceSheet(
    rules=[
        Price(match={"capacity_type": "spot"}, cpu_core_hour="0.012", memory_gib_hour="0.0016"),
        Price(cpu_core_hour="0.040", memory_gib_hour="0.0050", disk_gib_month="0.10"),
    ],
))
```

## `UsageCollection` — `cluster.usage`

```python
usage.query(
    start: date,
    end: date,                                # inclusive; today returns totals up to the last settle
    *,
    group_by: Sequence[str] = ("app_id",),    # optional; see keys below
    labels: Mapping[str, str] | None = None,  # optional; workload label filter
    daily: bool = False,                      # optional; one row per day instead of one total per group
) -> list[UsageRow]

usage.costs(
    start: date,
    end: date,
    *,
    group_by: Sequence[str] = ("app_id",),    # optional
    labels: Mapping[str, str] | None = None,  # optional
    daily: bool = False,                      # optional
    prices: PriceSheet | None = None,         # optional; default = the deployed sheet
) -> list[CostRow]
```

`group_by` keys: `kind`, `app_id`, `cron`, `volume`, `machine_id`, `instance_type`, `label:<key>`, `machine_label:<key>`. Rows whose group value is missing report it as `None`. Idle capacity rows have `kind="machine"` and `app_id=None`; group by `kind` to separate them.

`costs()` without a deployed sheet and without `prices=` raises `NotFoundError`. Both calls read from the contacted controller's `usage.db`; results are at most one settle interval (5 minutes) behind.

## `PriceCollection` — `cluster.prices`

```python
prices.get() -> PriceSheet                  # NotFoundError if none deployed
prices.deploy(
    sheet: PriceSheet,
    *,
    expected_revision: int | None = None,   # optional; cluster CAS
) -> Deployment
prices.remove(*, expected_revision: int | None = None) -> None
```

## Result types

Read-only snapshots returned by the cluster.

```python
class UsageRow:
    day: date | None                        # None unless daily=True
    group: dict[str, str | None]
    pod_ms: int
    cpu_reserved_core_ms: int
    cpu_used_core_ms: int
    cpu_burst_core_ms: int
    memory_reserved_mib_ms: int
    memory_used_mib_ms: int                 # approximate
    memory_burst_mib_ms: int                # approximate
    disk_mib_ms: int
    complete: bool                          # False if the range includes today

class CostRow:
    day: date | None
    group: dict[str, str | None]
    currency: str
    cpu: Decimal
    memory: Decimal
    disk: Decimal
    total: Decimal
    complete: bool
```

`CronRun` gains `usage: UsageRow | None`, filled in when the run finishes (`group` is `{"cron": name}`), so a one-off migration reports what it consumed.

## Later

- **Nabedra databases.** Sync `usage_days` to a Nabedra database so usage can be joined with business data and kept past the retention window. The row schema above is the export format.
- **Budget alerts.** A `usage.threshold_exceeded` event when a label group's cost passes a declared amount within a day or month.
- **Machine-hour pricing.** Pricing a machine by the hour and splitting its cost across the pods on it by reservation share. Resource prices plus idle rows cover the same need for now.
