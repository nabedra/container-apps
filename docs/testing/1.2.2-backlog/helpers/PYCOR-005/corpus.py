"""PYCOR-005: the corpus of declaration specs (Python SDK 1.2.2). Standard library only, so the live
script can be sent to a client container with this file in front of it.

Mapping of the 13 classes of the record to 1.2.2 (reading table of the backlog README, docs/api/v3.md,
docs/release-1.2*.md, sdk/python/README.md):

  record class   1.2.2
  App            App
  PodSpec        no class: "PodSpec.x" is the flat field x of App and Job (reserved_cpu, reserved_memory, ...)
  Autoscale      Autoscale
  Metric         Metric (factories cpu, memory, custom)
  Route          Route
  Handler        Job(on=[...]); a handler-only App is a Job with on=
  Volume         Volume
  Connection     no class: connects_to on the source App or Job (v3.md: the connections collection was removed)
  Cron           Job(schedule=...), or a manual Job
  Webhook        Webhook
  Secret         Secret
  PriceSheet     PriceSheet
  Price          Price
  added in 1.2   Job, MachineScale, PrivateImage, Login, IAM (nabedra_container_apps.aws)

A case is one instance. ``role`` is "min" (only the required arguments), "full" (every optional constructor
parameter set to a value other than its default, except the ones named in ``excl``) or "other".
``excl`` maps a parameter that the case leaves at its default to a value that must be refused when it is added
(the check builds that instance and expects ValidationError), so an exclusion is shown, not assumed.
"""

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
HOOK = "https://hooks.example.com/nca"

# record class -> 1.2.2 counterpart (or the sentence that removed it)
MAPPING = [
    ("App", "App", "same name"),
    ("PodSpec", "(none)", "table: `PodSpec.x` is the flat field `x` of `App` or `Job`; covered by the App and Job cases"),
    ("Autoscale", "Autoscale", "same name"),
    ("Metric", "Metric", "same name, 3 factories"),
    ("Route", "Route", "same name"),
    ("Handler", "Job(on=[...])", "table: `Handler(event, ...)` in an app is `Job(on=[...])`"),
    ("Volume", "Volume", "same name"),
    ("Connection", "(none)", "table: `Connection(a, b)` is `connects_to` on the source app; v3.md: the separate connections collection was removed"),
    ("Cron", "Job(schedule=...)", "table: `Cron(...)` is `Job(schedule=...)` or a manual `Job`"),
    ("Webhook", "Webhook", "same name"),
    ("Secret", "Secret", "same name"),
    ("PriceSheet", "PriceSheet", "same name"),
    ("Price", "Price", "same name"),
    ("(added)", "Job", "1.2: replaces Cron and Handler; manual, scheduled or on events"),
    ("(added)", "MachineScale", "1.2.2: cluster-level worker bounds"),
    ("(added)", "PrivateImage", "1.2.2: image with credentials"),
    ("(added)", "Login", "1.2.2: registry login of a PrivateImage"),
    ("(added)", "IAM", "1.2.2: ECR credentials of a PrivateImage (nabedra_container_apps.aws)"),
]

# the resource kind of the deploy envelope
KINDS = {"App": "app", "Job": "job", "Webhook": "webhook", "PriceSheet": "prices", "MachineScale": "machine_scale"}


class Case:
    def __init__(self, key, cls, factory, args, kw, role, excl=None, note=""):
        self.key, self.cls, self.factory, self.args, self.kw = key, cls, factory, args, kw
        self.role, self.excl, self.note = role, excl or {}, note

    def make(self, drop=None, add=None):
        kwargs = self.kw()
        if drop is not None:
            del kwargs[drop]
        if add:
            kwargs.update(add)
        return self.factory(*self.args, **kwargs)


def build_cases(nca):
    from nabedra_container_apps.aws import IAM

    App, Job, Autoscale, Metric, Route, Volume = nca.App, nca.Job, nca.Autoscale, nca.Metric, nca.Route, nca.Volume
    Secret, Login, PrivateImage = nca.Secret, nca.Login, nca.PrivateImage
    Price, PriceSheet, Webhook, MachineScale = nca.Price, nca.PriceSheet, nca.Webhook, nca.MachineScale
    cases = []

    def add(key, cls, factory, args, kw, role, excl=None, note=""):
        cases.append(Case(key, cls, factory, args, kw, role, excl, note))

    # -- Secret (no optional field: two different names) ----------------------------------------------------
    add("Secret/min", "Secret", Secret, ("db-password",), dict, "min", note="no optional field")
    add("Secret/full", "Secret", Secret, ("tls-key",), dict, "full", note="no optional field")

    # -- Metric: the 3 factories, and the constructor --------------------------------------------------------
    add("Metric.cpu/min", "Metric", Metric.cpu, (), lambda: dict(target=70), "min", note="factory cpu")
    add("Metric.cpu/full", "Metric", Metric.cpu, (), lambda: dict(target=35.5), "full", note="factory cpu: only target")
    add("Metric.memory/min", "Metric", Metric.memory, (), lambda: dict(target=80), "min", note="factory memory")
    add("Metric.memory/full", "Metric", Metric.memory, (), lambda: dict(target=12.5), "full", note="factory memory: only target")
    add("Metric.custom/min", "Metric", Metric.custom, ("queue",), lambda: dict(target=10), "min", note="factory custom, defaults")
    add("Metric.custom/full", "Metric", Metric.custom, ("queue_depth",),
        lambda: dict(target=2.5, aggregation="mean", source="external", max_age="90s"), "full", note="factory custom")
    add("Metric()/custom-full", "Metric", Metric, ("custom",),
        lambda: dict(target=7, name="latency", aggregation="mean", source="external", max_age="2h"), "full",
        note="the constructor itself, every optional parameter set")
    add("Metric()/cpu", "Metric", Metric, ("cpu",), lambda: dict(target=55), "other", note="the constructor, cpu type")

    # -- Autoscale: without rules, with rules, full ----------------------------------------------------------
    add("Autoscale/min", "Autoscale", Autoscale, (), lambda: dict(max=3), "min", note="no rules: the default cpu rule")
    add("Autoscale/rules", "Autoscale", Autoscale, (), lambda: dict(max=5, rules=[Metric.memory(target=80)]), "other",
        note="with rules, the rest default")
    add("Autoscale/full", "Autoscale", Autoscale, (), lambda: dict(
        min=2, max=10, rules=[Metric.cpu(target=60), Metric.memory(target=75),
                              Metric.custom("jobs", target=5, aggregation="mean", source="external", max_age="2m")],
        scale_up_cooldown="10s", scale_down_cooldown="10m"), "full")
    add("Autoscale/zero", "Autoscale", Autoscale, (), lambda: dict(
        min=0, max=4, rules=[Metric.custom("queue", target=20, aggregation="total", source="external", max_age="30s")],
        scale_up_cooldown="45s", scale_down_cooldown="1h"), "full", note="min=0 with an external total rule")

    # -- Route -----------------------------------------------------------------------------------------------
    add("Route/min", "Route", Route, ("web.example.com",), dict, "min")
    add("Route/full-http", "Route", Route, ("api.example.com",), lambda: dict(path="/v1", https=False), "full")
    add("Route/full-internal", "Route", Route, ("admin.example.com",), lambda: dict(path="/admin", https="internal"), "full")

    # -- Volume ----------------------------------------------------------------------------------------------
    add("Volume/min", "Volume", Volume, ("scratch",), dict, "min", note="ephemeral")
    add("Volume/persistent", "Volume", Volume, ("data",), lambda: dict(type="persistent", size="50Gi", retain=False), "full")
    add("Volume/local", "Volume", Volume, ("cache",), lambda: dict(type="local", size="10Gi", retain=False), "full")
    add("Volume/shared", "Volume", Volume, ("shared",), lambda: dict(type="shared", size="1Gi", retain=False), "full")
    add("Volume/ephemeral-size", "Volume", Volume, ("tmp",), lambda: dict(size="2Gi"), "other", note="ephemeral with a size")

    # -- Login, IAM, PrivateImage ----------------------------------------------------------------------------
    add("Login/min", "Login", Login, (), lambda: dict(username="acme-bot", password=Secret("registry-password")), "min",
        note="no optional field")
    add("Login/full", "Login", Login, (), lambda: dict(username="deploy", password=Secret("other-password")), "full",
        note="no optional field")
    add("IAM/min", "IAM", IAM, (), dict, "min", note="IAM(): the machine's role")
    add("IAM/full", "IAM", IAM, (), lambda: dict(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"), region="eu-west-1"), "full")
    add("IAM/region", "IAM", IAM, (), lambda: dict(region="us-east-1"), "other", note="role with a region")
    add("PrivateImage/login", "PrivateImage", PrivateImage, ("registry.example.com/acme/api:2",),
        lambda: dict(credentials=Login(username="acme-bot", password=Secret("registry-password"))), "full",
        note="no optional field")
    add("PrivateImage/iam-keys", "PrivateImage", PrivateImage, (f"{ECR}/web:3",),
        lambda: dict(credentials=IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"), region="eu-west-1")), "full",
        note="no optional field")
    add("PrivateImage/iam-role", "PrivateImage", PrivateImage, (f"{ECR}/jobs:3",), lambda: dict(credentials=IAM()), "min",
        note="no optional field")

    # -- MachineScale ----------------------------------------------------------------------------------------
    add("MachineScale/min", "MachineScale", MachineScale, (), lambda: dict(max=5), "min")
    add("MachineScale/full", "MachineScale", MachineScale, (), lambda: dict(min=2, max=20), "full")
    add("MachineScale/fixed", "MachineScale", MachineScale, (), lambda: dict(min=3, max=3), "other", note="min == max")

    # -- Price, PriceSheet -----------------------------------------------------------------------------------
    add("Price/min", "Price", Price, (), dict, "min", note="Price(): the default rule, all prices 0")
    add("Price/full", "Price", Price, (), lambda: dict(
        match={"tier": "gpu", "zone": "a"}, cpu_core_hour="0.012", memory_gib_hour="0.0016", disk_gib_month="0.10"), "full")
    add("Price/match-none", "Price", Price, (), lambda: dict(
        match=None, cpu_core_hour="0.040", memory_gib_hour="0.0050", disk_gib_month="0.10"), "other",
        note="Price(match=None), the record's case")
    add("PriceSheet/min", "PriceSheet", PriceSheet, (), lambda: dict(rules=[Price()]), "min")
    add("PriceSheet/full", "PriceSheet", PriceSheet, (), lambda: dict(
        currency="EUR", basis="used", rules=[
            Price(match={"tier": "gpu"}, cpu_core_hour="0.5", memory_gib_hour="0.01", disk_gib_month="0.2"),
            Price(match=None, cpu_core_hour="0.04", memory_gib_hour="0.005", disk_gib_month="0.10")]), "full")
    add("PriceSheet/reserved", "PriceSheet", PriceSheet, (), lambda: dict(
        currency="GBP", basis="reserved", rules=[Price(match={"zone": "b"}, cpu_core_hour="0.03"), Price()]), "full",
        note="the other basis")

    # -- Webhook ---------------------------------------------------------------------------------------------
    add("Webhook/min", "Webhook", Webhook, ("hook-min",), lambda: dict(url=HOOK, events=["app.*"], secret=Secret("hook-key")), "min")
    add("Webhook/full", "Webhook", Webhook, ("hook-infra",), lambda: dict(
        url=HOOK + "/infra", events=["capacity.needed", "machine.idle"], secret=Secret("hook-key-2"), infrastructure=True), "full")
    add("Webhook/events", "Webhook", Webhook, ("hook-events",), lambda: dict(
        url=HOOK + "/events", events=["app.ready", "run.*", "pod.failed"], secret=Secret("hook-key-3")), "other")

    # -- Job: manual, calendar schedule, interval schedule, event, infrastructure event ----------------------
    def workload(prefix):
        return dict(
            command=["/bin/report", "--all"], env={"MODE": "prod", "TOKEN": Secret(f"{prefix}-token")},
            reserved_cpu=0.5, max_cpu=2, reserved_memory="512Mi", max_memory="2Gi",
            files={"/etc/app.ini": "x=1\n", "/run/key.pem": Secret(f"{prefix}-key")},
            stop_timeout="2m", labels={"team": "data"}, requires={"pool": "batch"}, connects_to=["db", "statsd/udp"])

    add("Job/min", "Job", Job, ("job-manual",), lambda: dict(image="busybox"), "min", note="manual job")
    add("Job/handler-only", "Job", Job, ("job-handler",), lambda: dict(image="busybox", on=["run.failed"]), "other",
        note="the handler-only App of the record")
    add("Job/full-cron", "Job", Job, ("job-cron",), lambda: dict(
        image="ghcr.io/acme/report:3", **workload("cron"), schedule="0 3 * * *", timezone="Europe/Madrid",
        timeout="30m", retries=3, overlap="allow"), "full",
        excl={"on": ["app.*"], "infrastructure": True}, note="calendar schedule")
    add("Job/full-interval", "Job", Job, ("job-interval",), lambda: dict(
        image=PrivateImage("registry.example.com/acme/report:3", credentials=Login(username="bot", password=Secret("reg"))),
        **workload("interval"), schedule="5m", timeout="10m", retries=1, overlap="allow"), "full",
        excl={"on": ["app.*"], "infrastructure": True, "timezone": "UTC"}, note="interval schedule: no timezone")
    add("Job/full-event", "Job", Job, ("job-event",), lambda: dict(
        image=PrivateImage(f"{ECR}/audit:2", credentials=IAM()), **workload("event"),
        on=["app.degraded", "run.failed"], timeout="15m"), "full",
        excl={"schedule": "5m", "timezone": "UTC", "overlap": "allow", "retries": 1, "infrastructure": True},
        note="event job: no schedule, timezone, overlap or retries")
    add("Job/full-infrastructure", "Job", Job, ("job-infra",), lambda: dict(
        image="busybox", command=["/bin/responder"], env={"MODE": "prod", "TOKEN": Secret("infra-token")},
        reserved_cpu=0.5, max_cpu=1, reserved_memory="512Mi", max_memory="1Gi",
        files={"/etc/app.ini": "x=1\n", "/run/key.pem": Secret("infra-key")}, stop_timeout="2m",
        labels={"team": "infra"}, on=["capacity.needed", "machine.idle"], infrastructure=True, timeout="20m"), "full",
        excl={"schedule": "5m", "timezone": "UTC", "overlap": "allow", "retries": 1, "requires": {"pool": "batch"},
              "connects_to": ["db"]}, note="infrastructure responder: no placement requires, no grants")

    # -- App -------------------------------------------------------------------------------------------------
    def app_full(prefix):
        return dict(
            **workload(prefix), port=80, health="/healthz", metrics_port=9102, max_runtime="2h",
            volumes={"/data": Volume("data", type="persistent", size="50Gi", retain=False),
                     "/cache": Volume("cache", type="local", size="10Gi", retain=False),
                     "/tmp/scratch": Volume("scratch")})

    add("App/min", "App", App, ("app-min",), lambda: dict(image="nginx"), "min")
    add("App/scale-int-zero", "App", App, ("app-scale0",), lambda: dict(image="nginx:1.27", scale=0), "other", note="scale as int 0")
    add("App/full-autoscale", "App", App, ("app-full",), lambda: dict(
        image="ghcr.io/acme/web:3", **app_full("web"),
        routes=["web.example.com", Route("api.example.com", path="/v1", https=False), Route("adm.example.com", path="/a", https="internal")],
        scale=Autoscale(min=0, max=8, rules=[
            Metric.cpu(target=65), Metric.memory(target=70),
            Metric.custom("rps", target=100, aggregation="mean", source="app", max_age="30s"),
            Metric.custom("queue", target=10, aggregation="total", source="external", max_age="1m")],
            scale_up_cooldown="15s", scale_down_cooldown="10m")), "full", note="scale as Autoscale, volumes by path")
    add("App/full-int", "App", App, ("app-full-int",), lambda: dict(
        image=PrivateImage("registry.example.com/acme/web:4", credentials=Login(username="acme-bot", password=Secret("registry-password"))),
        **app_full("webint"), routes=[Route("int.example.com", path="/x", https="internal")], scale=3), "full",
        note="scale as int 3, a PrivateImage with Login")
    add("App/full-iam", "App", App, ("app-full-iam",), lambda: dict(
        image=PrivateImage(f"{ECR}/web:3", credentials=IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"), region="eu-west-1")),
        **app_full("webiam"), routes=["iam.example.com"], scale=Autoscale(min=1, max=3)), "full",
        note="a PrivateImage with IAM keys, Autoscale with its default rules")
    add("App/full-portless", "App", App, ("app-worker",), lambda: dict(
        image="busybox", **workload("worker"), port=None, metrics_port=9102, max_runtime="30m",
        volumes={"/data": Volume("data", type="local", size="5Gi", retain=False)},
        scale=Autoscale(min=0, max=4, rules=[Metric.custom("queue", target=20, aggregation="total", source="external", max_age="30s")])),
        "full", excl={"health": "/healthz", "routes": ["w.example.com"]}, note="port=None: no health and no routes")
    for seed in COMPOSITE_SEEDS:
        add(f"App/composite-seed{seed}", "App", lambda seed=seed: composite_app(nca, seed), (), dict, "composite",
            note=f"generated by random.Random({seed})")
    return cases


COMPOSITE_SEEDS = range(1, 11)
FEATURES = ("routes", "volumes", "env-plain", "env-secret", "files-plain", "files-secret", "labels", "requires",
             "connects_to", "autoscale-mixed", "scale-int", "private-login", "private-iam", "max_cpu", "max_memory",
             "health", "metrics_port", "max_runtime", "portless")


def composite_app(nca, seed):
    """A valid App built from random.Random(seed): every app-level feature that can be combined, each chosen by
    the generator. Same seed, same app."""
    import random

    from nabedra_container_apps.aws import IAM

    rng = random.Random(seed)
    Secret, Volume, Route, Metric, Autoscale = nca.Secret, nca.Volume, nca.Route, nca.Metric, nca.Autoscale
    kw = {}
    kind = ("plain", "login", "iam-keys", "iam-role")[(seed - 1) % 4]  # stratified so every image kind occurs
    ref = f"{ECR}/comp{seed}:{rng.randint(1, 9)}" if kind.startswith("iam") else f"registry.example.com/acme/comp{seed}:{rng.randint(1, 9)}"
    if kind == "plain":
        image = rng.choice(["nginx:1.27", f"ghcr.io/acme/comp{seed}:v{rng.randint(1, 9)}", f"comp{seed}"])
    elif kind == "login":
        image = nca.PrivateImage(ref, credentials=nca.Login(username=f"bot{seed}", password=Secret(f"reg-{seed}")))
    elif kind == "iam-keys":
        image = nca.PrivateImage(ref, credentials=IAM(access_key=f"AKIAEXAMPLE{seed}", secret_key=Secret(f"aws-{seed}"),
                                                      region=rng.choice(["eu-west-1", "us-east-1"])))
    else:
        image = nca.PrivateImage(ref, credentials=IAM())
    port = rng.choice([80, 3000, 8081, None, None])
    if port is not None:
        kw["port"] = port
    else:
        kw["port"] = None
    if rng.random() < 0.6:
        kw["command"] = [rng.choice(["/bin/app", "serve", "run"]), f"--seed={seed}"]
    if rng.random() < 0.8:
        env = {f"PLAIN_{i}": f"v{rng.randint(0, 99)}" for i in range(rng.randint(1, 2))}
        if rng.random() < 0.6:
            env.update({f"SECRET_{i}": Secret(f"env-{seed}-{i}") for i in range(rng.randint(1, 2))})
        kw["env"] = env
    mounts = {}
    for path, vtype in rng.sample([("/data", "persistent"), ("/cache", "local"), ("/scratch", "ephemeral"), ("/shared", "shared")],
                                  rng.randint(0, 3)):
        extra = {} if vtype == "ephemeral" else dict(size=f"{rng.randint(1, 50)}Gi", retain=rng.random() < 0.5)
        mounts[path] = Volume(f"v{len(mounts)}", type=vtype, **extra)
    if mounts:
        kw["volumes"] = mounts
    if rng.random() < 0.7:
        files = {f"/etc/comp{seed}.ini": f"seed={seed}\n"}
        if rng.random() < 0.6:
            files[f"/run/comp{seed}.key"] = Secret(f"file-{seed}")
        kw["files"] = files
    if rng.random() < 0.7:
        kw["labels"] = {"team": rng.choice(["a", "b", "c"]), "seed": str(seed)}
    if rng.random() < 0.5:
        kw["requires"] = {"pool": rng.choice(["batch", "web", "gpu"])}
    if rng.random() < 0.7:
        kw["connects_to"] = rng.sample(["db", "cache", "queue/udp", "stats/udp"], rng.randint(1, 3))
    cpu = rng.choice([0.1, 0.25, 0.5, 1])
    kw["reserved_cpu"] = cpu
    if rng.random() < 0.7:
        kw["max_cpu"] = round(cpu * rng.choice([2, 3]), 3)
    memory = rng.choice(["128Mi", "256Mi", "512Mi", "1Gi"])
    kw["reserved_memory"] = memory
    if rng.random() < 0.7:
        kw["max_memory"] = rng.choice(["2Gi", "4Gi", "8Gi"])
    if rng.random() < 0.5:
        kw["stop_timeout"] = f"{rng.randint(1, 9)}m"
    if rng.random() < 0.4:
        kw["max_runtime"] = f"{rng.randint(1, 12)}h"
    routes = []
    if port is not None:
        if rng.random() < 0.7:
            kw["health"] = rng.choice(["/", "/healthz", "/ready"])
        if rng.random() < 0.5:
            kw["metrics_port"] = port + 1000
        for i in range(rng.randint(0, 3)):
            domain = f"c{seed}-{i}.example.com"
            routes.append(domain if rng.random() < 0.4 else Route(domain, path=rng.choice(["/", "/api", "/v2"]),
                                                                  https=rng.choice([True, False, "internal"])))
        if routes:
            kw["routes"] = routes
    shape = rng.choice(["int", "default", "mixed", "mixed"])
    if shape == "int":
        kw["scale"] = rng.randint(0, 5)
    elif shape == "default":
        kw["scale"] = Autoscale(min=rng.randint(1, 2), max=rng.randint(3, 6))
    else:
        rules = [Metric.cpu(target=rng.randint(30, 90))]
        if rng.random() < 0.6:
            rules.append(Metric.memory(target=rng.randint(30, 90)))
        rules.append(Metric.custom("queue", target=rng.randint(5, 50), aggregation=rng.choice(["total", "mean"]),
                                   source="external", max_age=f"{rng.randint(10, 120)}s"))
        if "metrics_port" in kw:
            rules.append(Metric.custom("rps", target=rng.randint(5, 50), aggregation="mean", source="app", max_age="30s"))
        zero_ok = bool(routes) or rules[-1].aggregation == "total" and rules[-1].source == "external"
        kw["scale"] = Autoscale(min=rng.randint(0 if zero_ok else 1, 2), max=rng.randint(3, 9), rules=rules,
                                scale_up_cooldown=f"{rng.randint(5, 60)}s", scale_down_cooldown=f"{rng.randint(1, 15)}m")
    return nca.App(f"comp-{seed}", image=image, **kw)


def composite_features(app):
    """The features of a composite App, for the one-line summary and the coverage check."""
    found = set()
    plain = lambda v: not hasattr(v, "to_dict")  # a Secret is the only spec in env and files  # noqa: E731
    if app.routes:
        found.add("routes")
    if app.volumes:
        found.add("volumes")
    if any(plain(v) for v in app.env.values()):
        found.add("env-plain")
    if any(not plain(v) for v in app.env.values()):
        found.add("env-secret")
    if any(plain(v) for v in app.files.values()):
        found.add("files-plain")
    if any(not plain(v) for v in app.files.values()):
        found.add("files-secret")
    for name in ("labels", "requires", "connects_to"):
        if getattr(app, name):
            found.add(name)
    if not isinstance(app.scale, int):
        if len({r.type for r in app.scale.rules}) > 1:
            found.add("autoscale-mixed")
    else:
        found.add("scale-int")
    if hasattr(app.image, "credentials"):
        found.add("private-login" if hasattr(app.image.credentials, "username") else "private-iam")
    for name in ("max_cpu", "max_memory", "health", "metrics_port", "max_runtime"):
        if getattr(app, name) is not None:
            found.add(name)
    if app.port is None:
        found.add("portless")
    return found


def composite_summary(app):
    scale = app.scale if isinstance(app.scale, int) else f"auto{app.scale.min}-{app.scale.max}/{len(app.scale.rules)}rules"
    image = "plain" if isinstance(app.image, str) else type(app.image.credentials).__name__
    return (f"{app.id}: image {image}, port {app.port}, routes {len(app.routes)}, volumes {sorted(app.volumes)}, "
            f"env {len(app.env)}, files {len(app.files)}, labels {len(app.labels)}, requires {len(app.requires)}, "
            f"connects_to {len(app.connects_to)}, scale {scale}, cpu {app.reserved_cpu}/{app.max_cpu}, "
            f"memory {app.reserved_memory}/{app.max_memory}, health {app.health}, metrics_port {app.metrics_port}, "
            f"max_runtime {app.max_runtime}")


def build_live_apps(nca, image, suffix):
    """The apps of the live part: a minimal and a full App, the full one with ids ending in ``suffix``.
    Everything they reference (a target app ``pycor5-target``, the secrets ``pycor5-secret`` and
    ``pycor5-key``) is created by the caller. Returns {name: App}."""
    Secret, Volume, Route, Metric, Autoscale = nca.Secret, nca.Volume, nca.Route, nca.Metric, nca.Autoscale
    full = nca.App(
        f"pycor5-full-{suffix}", image=image, command=["sleep", "3600"],
        env={"MODE": "live", "TOKEN": Secret("pycor5-secret")},
        files={"/etc/pycor5.ini": "a=1\n", "/run/pycor5.key": Secret("pycor5-key")},
        reserved_cpu=0.1, max_cpu=0.5, reserved_memory="64Mi", max_memory="128Mi", stop_timeout="10s",
        labels={"suite": "pycor5"}, connects_to=["pycor5-target"],
        port=8080, health="/", metrics_port=9102, max_runtime="2h",
        routes=[Route(f"full-{suffix}.pycor5.test", https=False), Route(f"full-{suffix}.pycor5.test", path="/x", https="internal")],
        volumes={"/data": Volume("data", type="local", size="1Gi", retain=False), "/scratch": Volume("scratch")},
        scale=nca.Autoscale(min=1, max=2, rules=[Metric.cpu(target=60), Metric.memory(target=70),
                                                 Metric.custom("queue", target=10, aggregation="total", source="external", max_age="30s")],
                            scale_up_cooldown="20s", scale_down_cooldown="2m"))
    minimal = nca.App(f"pycor5-min-{suffix}", image=image)
    return {"full": full, "min": minimal}
