# Scaling

Part of [app](../app.md).

`App.scale` says how many pods of an app should exist. Machines are not scaled here: they are added and removed by your own handler (usually a [handler pod](../webhooks.md#handler-pods)) in response to webhook events ([machine autoscaling](../machines/autoscaling.md)).

```python
scale: int | Autoscale

App("api", pod_spec=..., scale=3)                               # always 3 pods
App("api", pod_spec=..., scale=Autoscale(min=1, max=100))       # 1–100 pods, CPU-driven by default
```

The default is `scale=1`. To change a fixed count, redeploy with a new value; there is no separate `scale()` method. Autoscaling is a persistent policy executed by the daemon leader; the SDK never runs it.

## `Autoscale`

```python
Autoscale(
    *,
    min: int = 1,                           # optional
    max: int,
    rules: Sequence[Metric] | None = None,  # optional; default [Metric.cpu(target=70)]
    scale_up_cooldown: Duration = "30s",    # optional
    scale_down_cooldown: Duration = "5m",   # optional
)
```

- `0 <= min <= max`; `max` must be positive. `min` defaults to 1, so `Autoscale(max=100)` with the default CPU rule is valid; `min=0` must be set explicitly and needs a rule that works at zero pods (below).
- Apps scale on `rules`. Without `rules`, the policy is `[Metric.cpu(target=70)]`.
- When added pods don't fit on any machine they stay pending, which is what produces `capacity.needed`. App autoscaling never waits for machines and never looks at machine counts.
- `min=0` requires at least one external, total-aggregation metric that can be observed at zero pods (e.g. a queue depth); CPU/memory-only zero-minimum policies are rejected. HTTP request-triggered wake-from-zero is deferred.
- Cooldowns/stabilization are persisted and survive leader changes. Repeated deploys do not reset the current autoscaled count. Only the leader commits count changes through Raft.

## `Metric`

An app autoscaling rule.

```python
@classmethod
Metric.cpu(*, target: float) -> Metric       # percent of CPU request, 0 < target <= 100

@classmethod
Metric.memory(*, target: float) -> Metric    # percent of memory request, 0 < target <= 100

@classmethod
Metric.custom(
    name: str,
    *,
    target: float,                         # positive; desired value per pod
    aggregation: Literal["total", "mean"] = "total", # optional
    source: Literal["app", "external"] = "app", # optional; app = scraped from metrics_port, external = apps.metrics_push
    max_age: Duration = "60s",             # optional
) -> Metric
```

- CPU/memory and mean rules: `desired = ceil(current_pods * observed_mean / target)`.
- Total rules: `desired = ceil(observed_total / target)`. A cluster-wide queue depth is reported once, not repeated by every pod. Per-pod samples are aggregated without duplicates.
- Take the maximum recommendation from valid rules and clamp to min/max. Missing/stale metrics cannot cause scale-down. Scale-up may proceed based on other valid rules. Do not infer demand from missing data or failed pods.
- Custom metrics require a producer. External total-aggregation metrics may remain available at zero pods and can trigger scale-up; per-pod mean rules cannot wake from zero. Authenticated metric submissions are scoped to the app; do not inject the cluster admin key into containers. Initially, trusted external producers can submit through the admin API; workload-scoped ingestion must be implemented before app-local untrusted producers are enabled.
- Arbitrary Python scaling functions are not serialized or executed.
