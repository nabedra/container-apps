# Nabedra Container Apps Python SDK

The 1.2.0 candidate uses admin API v3. It requires Python 3.11 or newer and uses the standard library. Install from the repository root with `python -m pip install ./sdk/python`.

## Connect and deploy

Use `Cluster.from_env()` to read `NCA_ENDPOINT` and `NCA_API_KEY`. To supply credentials directly use `Cluster("https://controller.example.com:7400", api_key=key)`. The API key carries the cluster CA. Keep it private.

```python
from nabedra_container_apps import App, Cluster, Job

web = App("web", image="nginx", port=80, routes=["web.example.com"])
report = Job("report", image="busybox", command=["echo", "finished"])

with Cluster.from_env() as cluster:
    preview = cluster.deploy(web, report, dry_run=True)
    print(preview.changes, preview.resolved_images)
    deployment = cluster.deploy(preview)
    deployment.wait_ready(timeout="5m")
    run = cluster.jobs.run("report")
    result = cluster.jobs.runs.wait(run.id)
    print(result.state)
    for line in cluster.jobs.runs.logs(run.id):
        print(line.message)
```

The submitted declarations commit together. Readiness follows the submitted app generations. A job becomes ready when registered. Review the changes before committing a preview. A relevant change in ownership or dependencies makes a preview stale. For direct application use `cluster.deploy(web, report)`. Include `refresh_images=True` to resolve tags again.

## Choose a budget for each replica

```python
worker = App(
    "worker", image="ghcr.io/acme/worker:2", port=None, scale=3,
    reserved_cpu=0.5, max_cpu=2,
    reserved_memory="512Mi", max_memory="1Gi",
    requires={"pool": "batch"},
    max_runtime="2h", stop_timeout="5m",
)
```

The scheduler needs a matching machine with 0.5 core and 512 MiB available for each replica. Each can use up to 2 cores and 1 GiB. If you omit either maximum, that resource is capped at its reservation. Leave `max_runtime` unset for a service that should run indefinitely. Set `port=None` for process readiness without a listener.

```python
with Cluster.from_env() as cluster:
    cluster.deploy(worker)
    cluster.apps.set_max_runtime("worker", "3h")
    status = cluster.apps.status("worker")
    print(status.started_at, status.expires_at, status.max_runtime)
    cluster.apps.set_max_runtime("worker", None)
```

The limit measures total elapsed time since the first replica started in this activation. A live override survives redeploys. Clearing it removes the current deadline. An explicit start after a stop restores the declared default. The separate shutdown grace starts at SIGTERM. SDK duration arguments accept positive strings, numeric seconds or `datetime.timedelta`. Serialized durations are milliseconds.

## Files, grants and data

```python
from nabedra_container_apps import Secret, Volume

api = App(
    "api", image="ghcr.io/acme/api:2",
    connects_to=["db", "statsd/udp"],
    files={"/app/config.ini": "mode=production\n", "/run/keys/key.pem": Secret("tls-key")},
    volumes={"/cache": Volume("cache")},
)
```

Create secrets with `cluster.secrets.set(name, value)`. An equal value leaves the version unchanged. The target apps and secret must exist when the batch commits. The target's primary port is reachable at `db.internal`. `0.db.internal` names its first serving slot. Inspect incoming grants with `cluster.apps.sources("db")` before removal. `disconnect=True` rewrites referring declarations as part of removal.

Use `Volume("data", type="local", size="50Gi")` for host-pinned storage. Persistent and shared storage require configured infrastructure responders. Inspect `cluster.volumes.list(state="retained")` and use `cluster.deploy(app, adopt=[volume_id])` to claim a compatible retained disk. `cluster.volumes.remove(volume_id)` requests irreversible disposal.

## Serve your own certificate

```python
with Cluster.from_env() as cluster:
    cert = cluster.certificates.add("site.crt", "chain.crt", "site.key")
    print(cert.id, cert.domains, cert.expires_at, cert.routes)
```

Pass every file you were given, in any order, as paths or `bytes`. Add `password=` for an encrypted key or a PFX bundle. Every `https=True` route whose domain the certificate covers serves it at once. A failed check raises `ValidationError` and stores nothing. Renew by adding the new files. `cluster.certificates.remove(cert.id)` raises `ConflictError` while a route depends on it, unless `force=True`. The private key is never returned.

## Runs and permissions

```python
nightly = Job("nightly", image="busybox", command=["date"], schedule="0 3 * * *")
observer = Job("audit", image="ghcr.io/acme/audit:2", on=["machine.idle"])
```

Scheduled jobs skip overlapping occurrences by default. `overlap="allow"` permits concurrency. Manual and scheduled attempts have a one-hour default timeout. Event jobs receive `Event.from_env()`. Only trusted infrastructure responders should declare `infrastructure=True`. Review the [provider prerequisites](../../aws-handler/README.md) before configuring AWS.

Use `cluster.machines.invite()` for enrollment. `cluster.tokens.create(scope="deploy", workloads=["app/web", "job/report"])` issues a key scoped to existing ordinary workloads. The holder can change code and therefore has the workload's existing access. Use `cluster.machines.get(id).resources` for machine capacity.

## Concurrency and errors

A fetched declaration's `version` is read-only. Pass it as `if_version` for removal or rollback. `to_dict()` excludes read metadata. Use `App.from_dict(data)` or `Job.from_dict(data)` to validate a declaration locally.

`DeploymentError` carries the deployment ID, target details and `state` of `failed`, `stopped`, `superseded` or `timeout`. A caller timeout leaves the workload running. Other waits raise `WaitTimeoutError`, which also inherits Python's `TimeoutError`. After `UnknownOutcomeError` reconcile run history or other state before issuing another non-repeatable command.

See [admin API v3](../../docs/api/v3.md), the [upgrade procedure](../../docs/upgrade-1.2.md) and [launch gates](../../docs/testing/1.2.0/LAUNCH.md).
