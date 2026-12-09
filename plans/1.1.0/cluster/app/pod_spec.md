# PodSpec

Part of [app](../app.md).

## `PodSpec`

What runs in each pod (also used by crons).

```python
PodSpec(
    image: str,                              # e.g. "ghcr.io/acme/api:1.0" or "...@sha256:..."
    *,
    port: int = 8080,                        # optional; where the process listens; injected as $PORT
    cpu: float = 0.25,                       # optional; cores reserved
    memory: Size = "256Mi",                  # optional; memory reserved
    max_cpu: float | None = None,            # optional; burst cap; None = cpu is the hard cap
    max_memory: Size | None = None,          # optional; burst cap; None = memory is the hard cap
    env: Mapping[str, str | Secret] | None = None, # optional
    command: Sequence[str] | None = None,    # optional; argv replacing the image's entrypoint + cmd
    health: str | None = None,               # optional; HTTP path; None = TCP check on port
    metrics_port: int | None = None,         # optional; /metrics port; injected as $METRICS_PORT
)
```

**image.** A plain OCI reference string. The daemon resolves tags to a digest on first deploy and pins it; redeploying the same string reuses the pinned digest, `refresh_images=True` re-resolves it, and rollbacks use the historical digest. Private images pull with the login whose host matches the image ([registries](../registries.md)). Building and pushing images is outside the SDK.

**port.** Every pod has its own IP, so ports never collide and nothing is published on the host. `port` only says where the process listens; routes, health checks and connections use it. Apps that read `$PORT` need nothing; images with a fixed port (Postgres 5432, nginx 80) declare it.

**cpu / memory / max_cpu / max_memory.** `cpu` and `memory` are reserved: the scheduler only places a pod where they are free, pods that fit nowhere produce a `capacity.needed` event ([machine autoscaling](../machines/autoscaling.md)), and `Metric.cpu`/`Metric.memory` percentages are relative to them. Without a `max_*`, the reserved value is also the hard cap. With one, the pod may use idle capacity on its machine up to that max (`max_cpu >= cpu`, `max_memory >= memory`).

- CPU bursting is always safe: when the machine gets busy, bursting pods are throttled back toward their reservation.
- Memory can't be taken back without killing a process. If a machine runs out of memory, the daemon OOM-kills pods that are above their reserved `memory` first, largest overshoot first; a pod within its reservation is never killed for another pod's burst. Set `max_memory` only for apps that tolerate an occasional restart.

**health.** One endpoint covers startup, readiness and liveness. The daemon calls `GET <health>?probe=ready` to decide whether a pod gets traffic and `GET <health>?probe=live` to decide whether to restart it; 2xx/3xx is healthy. Apps can ignore the query string (one behavior for both) or branch on it, e.g. answer `live` with 200 while a database is down and `ready` with 503, so pods leave traffic without being restarted. Failures during the first minutes after start don't trigger restarts. The daemon never restarts every pod of an app at once for failing health: if all fail together, they're pulled from traffic and left running. Without `health`, a successful TCP connect to `port` means healthy.

**Stopping.** Pods are removed from traffic, sent SIGTERM, given 30 s, then SIGKILLed. There are no lifecycle hooks.

**metrics_port.** When set, `http://<pod-ip>:<metrics_port>/metrics` is scraped every 15 s for `Metric.custom(source="app")` rules. Never exposed through routes or connections.

## `ImageCollection` — `cluster.images`

```python
images.resolve(image: str) -> str           # registry lookup; returns digest-pinned reference
```

Image building, publishing and registry hosting are external responsibilities. No implicit Docker build on the developer machine.
