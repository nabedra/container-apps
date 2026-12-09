# Crons

Part of [cluster](../cluster.md).

## `Cron`

A container that runs on a schedule or on demand. There is no separate `Job` type: a one-off task (a migration, say) is a cron with no schedule that you trigger with `crons.runs.trigger()`. IDs are cluster-global.

```python
Cron(
    cron_id: str,
    *,
    pod_spec: PodSpec,
    schedule: str | None = None,           # optional; "5m" interval or five-field cron expression; None = manual runs only
    timezone: str = "UTC",                 # optional; IANA timezone; cron expressions only
    app_id: str | None = None,             # optional; app network/ownership context
    retries: int = 0,                      # optional; retries after first attempt
    timeout: Duration | None = None,       # optional
    labels: Mapping[str, str] | None = None, # optional; filtering and cost grouping
)
```

`schedule` takes either an interval (`"5m"`, `"1h"`, `"1d"`; minimum `"1m"`) or a five-field cron expression (`"0 3 * * *"`). The two forms can't be confused: an interval is a number plus a unit, a cron expression has five space-separated fields. Intervals are anchored to the Unix epoch, not to deploy time, so occurrences fall at fixed times (`"5m"` runs at :00, :05, :10, ...) and redeploying doesn't shift them. Setting `timezone` with an interval is an error.

Deploying a cron registers its definition; it executes only on its schedule or via `crons.runs.trigger()`. Each run is pinned to the cron revision and image digest. Retries may execute more than once; code must be idempotent where required. `health` and `port` are ignored for crons: a run succeeds when the process exits 0. Scheduled occurrences are durable and deduplicated by cron ID and occurrence time. The daemon stops scheduling the moment the scheduler goes down, so no backlog builds up. Occurrences missed during the outage are skipped, not replayed, and scheduling resumes at the next occurrence once it's back. This is daemon behavior with no SDK surface, and it is separate from `crons.pause()`: a cron is never left paused after an outage. Pausing/resuming is operational state, not a change to the declaration. Which runs are active is read with `crons.runs.list(state="running")`.

## `CronCollection` — `cluster.crons`

```python
crons.list() -> list[Cron]
crons.get(cron_id: str) -> Cron
crons.deploy(cron: Cron, *, expected_revision: int | None = None) -> Deployment # optional CAS
crons.remove(cron_id: str, *, expected_revision: int | None = None) -> None # optional CAS
crons.pause(cron_id: str) -> None
crons.resume(cron_id: str) -> None
```

Methods on `crons` act on the cron definition and take its `cron_id`. Everything about individual runs lives under `crons.runs`.

## `CronRunCollection` — `cluster.crons.runs`

```python
runs.trigger(cron_id: str) -> CronRun     # explicit run, not a scheduled occurrence

runs.list(
    cron_id: str | None = None,             # optional; all crons
    *,
    state: RunState | None = None,          # optional; state="running" lists active runs
    limit: int | None = None,               # optional
) -> list[CronRun]

runs.get(run_id: str) -> CronRun
runs.cancel(run_id: str) -> None
runs.wait(
    run_id: str,
    *,
    timeout: Timeout | None = "5m",        # optional
) -> CronRun

runs.logs(
    run_id: str,
    *,
    follow: bool = False,                   # optional
    tail: int | None = None,                # optional
) -> Iterator[Log]
```

`trigger` takes the parent cron's `cron_id`; every other run method takes a `run_id`. `trigger` creates a new logical run. A dropped connection is retried by the SDK without creating a second run. If the retry budget runs out after the request may have arrived, `trigger` raises `UnknownOutcomeError`; check `runs.list(cron_id)` before triggering again. A caller that calls `trigger` again after a crash gets a new run, so manual-run code must be idempotent, as with retries. A run is pinned to the cron revision and image digest. `cancel` is idempotent; `wait` returns terminal status (success/failure/cancel) and raises timeout only if still pending. `crons.remove` refuses active runs.

## Result types

Read-only snapshots returned by the cluster.

```python
RunState = Literal["pending", "running", "succeeded", "failed", "cancelled"]

class CronRun:                              # finite workload execution status
    id: str
    cron_id: str
    revision: int
    attempt: int
    state: RunState
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    message: str | None
    usage: UsageRow | None                 # planned; set when the run finishes, see usage
```
