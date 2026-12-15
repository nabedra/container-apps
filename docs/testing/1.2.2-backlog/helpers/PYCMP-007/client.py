"""PYCMP-007 client: calls every public method of the 1.2.2 surface (docs/api/v3.md, sdk/python/README.md).

This file is only type-checked, never run. Each `reveal_type` line ends with a marker `# Rnn`; check.py
maps the checker output back to the marker by line number.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from nabedra_container_apps import (
    App,
    AppStatus,
    Autoscale,
    Certificate,
    Change,
    CheckResult,
    Cluster,
    ClusterResources,
    ClusterStatus,
    CostRow,
    Delivery,
    Deployment,
    DeploymentStatus,
    Event,
    Job,
    JobRun,
    Log,
    Login,
    Machine,
    MachineScale,
    MachineScaleStatus,
    Metric,
    Metrics,
    Pod,
    Preview,
    Price,
    PriceSheet,
    PrivateImage,
    Revision,
    Route,
    Secret,
    SecretInfo,
    Source,
    Token,
    UsageRow,
    Volume,
    VolumeStatus,
    Watch,
    Webhook,
    aws,
    webhook,
)


def declarations() -> None:
    ecr = aws.IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"), region="eu-west-1")
    role = aws.IAM()
    login = Login(username="acme-bot", password=Secret("registry-password"))
    private = PrivateImage("registry.example.com/acme/web:3", credentials=login)
    ecr_image = PrivateImage("123456789012.dkr.ecr.eu-west-1.amazonaws.com/web:3", credentials=ecr)
    role_image = PrivateImage("123456789012.dkr.ecr.eu-west-1.amazonaws.com/web:3", credentials=role)
    metric = Metric("cpu", target=0.7)
    cpu = Metric.cpu(target=0.7)
    memory = Metric.memory(target=0.8)
    custom = Metric.custom("rps", target=100.0, aggregation="total", source="external", max_age="60s")
    scale = Autoscale(min=0, max=20, rules=[cpu, memory, custom, metric],
                      scale_up_cooldown="30s", scale_down_cooldown=dt.timedelta(minutes=5))
    route = Route("web.example.com", path="/", https="internal")
    volume = Volume("data", type="local", size="50Gi", retain=True)
    app = App(
        "web", image=private, command=["serve"], env={"MODE": "production", "KEY": Secret("api-key")},
        reserved_cpu=0.5, max_cpu=2, reserved_memory="512Mi", max_memory="1Gi",
        files={"/app/config.ini": "mode=production\n", "/run/keys/key.pem": Secret("tls-key")},
        stop_timeout="30s", labels={"team": "web"}, requires={"pool": "batch"}, connects_to=["db", "statsd/udp"],
        port=80, health="/health", metrics_port=9090, routes=["web.example.com", route],
        volumes={"/cache": volume}, scale=scale, max_runtime="2h",
    )
    plain = App("plain", image="nginx", scale=3)
    job = Job(
        "report", image=ecr_image, command=["echo", "finished"], env={"A": "b"}, reserved_cpu=0.25, max_cpu=1.0,
        reserved_memory="256Mi", max_memory=1024, files={"/a": "b"}, stop_timeout=30, labels={"a": "b"},
        requires={"pool": "batch"}, connects_to=["db"], schedule="0 3 * * *", timezone="Europe/Madrid",
        timeout="1h", retries=2, overlap="allow",
    )
    watcher = Job("audit", image=role_image, on=["machine.idle"], infrastructure=True)
    hook = Webhook("alerts", url="https://hooks.example.com/nca", events=["app.*"], secret=Secret("hook-secret"),
                   infrastructure=False)
    sheet = PriceSheet(currency="EUR", rules=[Price(match={"pool": "batch"}, cpu_core_hour="0.012",
                                                    memory_gib_hour="0.0016", disk_gib_month="0.1")],
                       basis="reserved+burst")
    machine_scale = MachineScale(min=2, max=20)
    provider = aws.infra(image="ghcr.io/acme/nca-machines:1", subnets={"eu-west-1a": "subnet-1"},
                         launch_template="lt-1", id="aws", instance_types=["t3.large"], efs="fs-1")
    # to_dict / from_dict
    doc: dict[str, Any] = app.to_dict()
    app2: App = App.from_dict(doc)
    job2: Job = Job.from_dict(job.to_dict())
    hook2: Webhook = Webhook.from_dict(hook.to_dict())
    sheet2: PriceSheet = PriceSheet.from_dict(sheet.to_dict())
    scale2: MachineScale = MachineScale.from_dict(machine_scale.to_dict())
    resources = Cluster.resources_from_dict({"resources": [{"kind": "app", "spec": doc}]})
    print(plain, watcher, provider, app2, job2, hook2, sheet2, scale2, resources, route.id, scale.rules, volume.size)


def webhook_receiver(body: bytes, headers: dict[str, str]) -> None:
    event: Event = webhook.verify(body, headers, secret="signing-secret", max_skew="5m")
    print(event.type, event.data, event.cursor, event.app_id, event.job_id, event.run_id, event.timestamp)


def job_side() -> Event:
    return Event.from_env()


def sync_calls(key: str, cluster: Cluster) -> None:
    c = Cluster("https://controller.example.com:7400", api_key=key, timeout="30s")
    reveal_type(c)  # R01
    env_cluster = Cluster.from_env()
    reveal_type(env_cluster)  # R02
    print(cluster.endpoint)

    app = App("web", image="nginx", port=80, routes=["web.example.com"])
    report = Job("report", image="busybox", command=["echo", "finished"])

    # cluster level
    status: ClusterStatus = cluster.status()
    resources: ClusterResources = cluster.resources()
    metrics: Metrics = cluster.metrics()
    print(status.revision, resources.available.cpu, metrics.cpu_usage)

    # deploy: direct, preview, commit of a preview
    deployment = cluster.deploy(app, report, refresh_images=True, adopt=["vol-1"])
    reveal_type(deployment)  # R03
    preview = cluster.deploy(app, report, dry_run=True)
    reveal_type(preview)  # R04
    committed = cluster.deploy(preview)
    reveal_type(committed)  # R05
    reviewed: Preview = preview
    changes: tuple[Change, ...] = reviewed.changes
    images: dict[str, dict[str, str]] = preview.resolved_images
    print(changes, images, deployment.id, deployment.revision, deployment.action, deployment.app_id)
    dstatus = committed.wait_ready(timeout="5m")
    reveal_type(dstatus)  # R23
    current: DeploymentStatus = committed.status()
    print(current.state, dstatus.apps)

    # apps
    apps = cluster.apps.list(labels={"team": "web"})
    reveal_type(apps)  # R06
    one = cluster.apps.get("web")
    reveal_type(one)  # R07
    removed: list[Change] = cluster.apps.remove("web", disconnect=True, if_version=3)
    sources: list[Source] = cluster.apps.sources("db")
    cluster.apps.set_max_runtime("web", "3h")
    cluster.apps.set_max_runtime("web", None)
    cluster.apps.start("web")
    cluster.apps.stop("web")
    restarted: Deployment = cluster.apps.restart("web")
    rolled: Deployment = cluster.apps.rollback("web", 2, if_version=3)
    astatus = cluster.apps.status("web")
    reveal_type(astatus)  # R18
    typed_status: AppStatus = astatus
    print(typed_status.state, typed_status.message)
    ametrics: Metrics = cluster.apps.metrics("web")
    pods: list[Pod] = cluster.apps.pods("web")
    history: list[Revision] = cluster.apps.history("web", limit=5)
    with cluster.apps.logs("web", follow=False, pod_id="p1", tail=10, stream="stderr") as stream:
        for line in stream:
            text: str = line.message
            print(text)
    cluster.apps.metrics_push("web", "queue_depth", 3.0, pod_id="p1", timestamp=dt.datetime.now(dt.timezone.utc))
    print(removed, sources, restarted, rolled, ametrics, pods, history)

    # jobs and runs
    jobs: list[Job] = cluster.jobs.list()
    job: Job = cluster.jobs.get("report")
    run = cluster.jobs.run("report")
    reveal_type(run)  # R10
    waited = cluster.jobs.runs.wait(run.id, timeout=60)
    reveal_type(waited)  # R17
    cluster.jobs.pause("report")
    cluster.jobs.resume("report")
    cluster.jobs.remove("report", if_version=1)
    runs: list[JobRun] = cluster.jobs.runs.list("report", state="failed", limit=10)
    got: JobRun = cluster.jobs.runs.get(run.id)
    cluster.jobs.runs.cancel(run.id)
    run_logs = cluster.jobs.runs.logs(run.id, attempt=1, follow=True, tail=5)
    reveal_type(run_logs)  # R22
    for entry in run_logs:
        log: Log = entry
        print(log.attempt)
    run_logs.close()
    print(jobs, job, runs, got)

    # machines and machine scale
    machines = cluster.machines.list(labels={"pool": "batch"}, state="active")
    reveal_type(machines)  # R24
    machine: Machine = cluster.machines.get("m1")
    drain: dict[str, Any] = cluster.machines.drain_status("m1")
    mm: Metrics = cluster.machines.metrics("m1")
    mp: list[Pod] = cluster.machines.pods("m1")
    invite: Token = cluster.machines.invite(role="worker", labels={"pool": "batch"}, expires_in="15m", max_uses=2)
    cluster.machines.label("m1", {"pool": "batch", "old": None})
    cluster.machines.drain("m3", timeout="10m")
    cluster.machines.remove("m3", force=True)
    scale = cluster.machine_scale.get()
    reveal_type(scale)  # R19
    typed_scale: MachineScaleStatus = scale
    cluster.machine_scale.remove()
    print(machine, drain, mm, mp, invite, typed_scale.workers, typed_scale.joining)

    # secrets, certificates, volumes
    info = cluster.secrets.set("tls-key", "value")
    reveal_type(info)  # R21
    secrets: list[SecretInfo] = cluster.secrets.list()
    secret: SecretInfo = cluster.secrets.get("tls-key")
    cluster.secrets.remove("tls-key")
    cert = cluster.certificates.add("site.crt", Path("chain.crt"), b"key bytes", password="pw")
    reveal_type(cert)  # R20
    certs: list[Certificate] = cluster.certificates.list()
    cert2: Certificate = cluster.certificates.get(cert.id)
    cluster.certificates.remove(cert.id, force=True)
    volumes: list[VolumeStatus] = cluster.volumes.list(state="retained", app_id="db")
    volume: VolumeStatus = cluster.volumes.get("vol-1")
    cluster.volumes.remove("vol-1")
    cluster.volumes.done("req-1", external_id="ext", nfs="host:/export", device="/dev/sdf")
    cluster.volumes.failed("req-1", "no capacity")
    print(secrets, secret, certs, cert2, volumes, volume)

    # tokens, usage, prices, webhooks
    token = cluster.tokens.create(scope="deploy", expires_in="1d", workloads=["app/web", "job/report"])
    reveal_type(token)  # R16
    tokens: list[Token] = cluster.tokens.list()
    cluster.tokens.revoke(token.id)
    print(tokens)
    start, end = dt.date(2026, 1, 1), dt.date(2026, 1, 31)
    usage: list[UsageRow] = cluster.usage.query(start, end, group_by=["app_id"], labels={"team": "web"}, daily=True)
    costs = cluster.usage.costs(start, end, group_by=("app_id",), labels=None, daily=False,
                                prices=PriceSheet(rules=[Price(cpu_core_hour="0.01")]))
    reveal_type(costs)  # R11
    reveal_type(costs[0].total)  # R12
    reveal_type(costs[0].cpu)  # R13
    reveal_type(costs[0].memory)  # R14
    reveal_type(costs[0].disk)  # R15
    row: CostRow = costs[0]
    print(usage, row.currency, row.complete, row.day, row.group)
    sheet: PriceSheet = cluster.prices.get()
    cluster.prices.remove(if_version=2)
    hooks: list[Webhook] = cluster.webhooks.list()
    hook: Webhook = cluster.webhooks.get("alerts")
    cluster.webhooks.remove("alerts", if_version=1)
    check: CheckResult = cluster.webhooks.test("alerts")
    deliveries: list[Delivery] = cluster.webhooks.deliveries("alerts", limit=5)
    print(sheet, hooks, hook, check, deliveries)

    # events
    watch = cluster.watch(events=["app.*", "job.run"], cursor=10)
    reveal_type(watch)  # R08
    typed_watch: Watch = watch
    cursor: int | None = typed_watch.cursor
    for event in watch:
        reveal_type(event)  # R09
        print(event.id, cursor)
        break
    watch.close()
    with cluster.watch() as everything:
        for event in everything:
            print(event.type)
            break

    cluster.close()
    with Cluster.from_env() as scoped:
        scoped.status()


async def async_calls(cluster: Cluster) -> None:
    async for event in cluster.watch(events=None, cursor=None):
        reveal_type(event)  # R25
        print(event.type)
        break
