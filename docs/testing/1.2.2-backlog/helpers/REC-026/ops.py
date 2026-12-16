#!/usr/bin/env python3
"""REC-026, client side: runs in the client container with the SDK (``python3 /tmp/ops.py STEP``, copied there by check.py).

NCA_ENDPOINT and NCA_API_KEY name the cluster; NCA_FIXTURE_IMAGE is the busybox of the fixture registry.
Steps (each prints one JSON line starting with its name; no secret value is known here):

    apps N      deploy `web` (2 pods) and `api` (1 pod, connects to web) as variant N; wait until ready
    scratch     deploy `scratch` (a retained local volume), wait, then remove it (a retained volume stays)
    jobs        deploy the two scheduled jobs `nightly` and `weekly` (schedules far in the future), run
                `nightly` once by hand and wait for the finished run, then pause both
    misc        deploy the price sheet, the machine scale and the two webhooks
    late        the five writes after the backup (a different kind each); needs the new secret value on stdin
    sdk-dump    the SDK listings of every collection, as one JSON document on stdout
"""
import dataclasses
import json
import os
import sys
import time

from nabedra_container_apps import App, Cluster, Job, MachineScale, Price, PriceSheet, Secret, Volume, Webhook

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"


def say(tag, **data):
    print(tag + " " + json.dumps(data, sort_keys=True, default=str), flush=True)


def apps(variant):
    web = App("web", port=8080, health="/", scale=2, env={"S1": Secret("sec-a"), "S2": Secret("sec-b"), "VARIANT": str(variant)},
              command=["sh", "-c", SERVE], **KW)
    api = App("api", port=8080, health="/", scale=1, env={"S3": Secret("sec-c"), "S4": Secret("sec-d"), "VARIANT": str(variant)},
              connects_to=["web"], command=["sh", "-c", SERVE], **KW)
    return web, api


def main(cluster, step):
    if step == "apps":
        d = cluster.deploy(*apps(sys.argv[2]))
        d.wait_ready(timeout="240s")
        say("apps", variant=sys.argv[2], deployment=d.id, revision=d.revision)
    elif step == "scratch":
        s = App("scratch", port=8080, health="/", scale=1, command=["sh", "-c", SERVE],
                volumes={"/data": Volume("data", type="local", size="64Mi", retain=True)}, **KW)
        d = cluster.deploy(s)
        d.wait_ready(timeout="240s")
        say("scratch deployed", deployment=d.id, revision=d.revision)
        cluster.apps.remove("scratch")
        for _ in range(60):
            v = cluster.volumes.list(state="retained", app_id="scratch")
            if v:
                break
            time.sleep(2)
        say("scratch removed", retained=[str(x.id) for x in v])
    elif step == "jobs":
        env = {"S1": Secret("sec-a")}
        nightly = Job("nightly", schedule="3 3 29 2 *", timezone="UTC", env=env, command=["sh", "-c", "echo nightly ran"], **KW)
        weekly = Job("weekly", schedule="5 4 29 2 *", timezone="UTC", env={}, command=["sh", "-c", "echo weekly ran"], **KW)
        d = cluster.deploy(nightly, weekly)
        say("jobs deployed", deployment=d.id, revision=d.revision)
        run = cluster.jobs.run("nightly")
        run = cluster.jobs.runs.wait(run.id, timeout="240s")
        say("run finished", run_id=run.id, state=str(run.state))
        cluster.jobs.pause("nightly")
        cluster.jobs.pause("weekly")
        say("jobs paused", jobs=[(j.id, j.paused) for j in cluster.jobs.list()])
    elif step == "misc":
        prices = PriceSheet(currency="USD", basis="reserved+burst",
                            rules=[Price(match={"capacity_type": "spot"}, cpu_core_hour="0.012", memory_gib_hour="0.0016", disk_gib_month="0"),
                                   Price(cpu_core_hour="0.040", memory_gib_hour="0.0050", disk_gib_month="0.10")])
        d1 = cluster.deploy(prices, MachineScale(min=0, max=2))
        say("prices and machine scale", deployment=d1.id, revision=d1.revision)
        d2 = cluster.deploy(Webhook("hook-a", url="https://hooks.example.invalid/a", events=["app.deleted"], secret=Secret("sec-c")),
                            Webhook("hook-b", url="https://hooks.example.invalid/b", events=["capacity.needed"], secret=Secret("sec-d")))
        say("webhooks", deployment=d2.id, revision=d2.revision)
    elif step == "late":
        new = sys.stdin.read().strip()
        out = {}
        out["1 secret changed"] = cluster.secrets.set("sec-a", new).version
        t = cluster.tokens.create(scope="read")
        out["2 token created"] = t.id
        d = cluster.deploy(App("late-app", port=8080, scale=1, command=["sh", "-c", SERVE], **KW))
        out["3 app deployed"] = d.revision
        cluster.jobs.resume("weekly")
        out["4 job resumed"] = "weekly"
        d = cluster.deploy(Webhook("late-hook", url="https://hooks.example.invalid/c", events=["app.deleted"], secret=Secret("sec-b")))
        out["5 webhook deployed"] = d.revision
        say("late", **out)
    elif step == "sdk-dump":
        say_dump(cluster)
    else:
        raise SystemExit("unknown step")


def plain(x):
    if hasattr(x, "to_dict"):
        return x.to_dict()
    if dataclasses.is_dataclass(x):
        return {f.name: plain(getattr(x, f.name)) for f in dataclasses.fields(x)}
    if isinstance(x, (list, tuple)):
        return [plain(i) for i in x]
    if isinstance(x, dict):
        return {str(k): plain(v) for k, v in x.items()}
    if hasattr(x, "isoformat"):
        return x.isoformat()
    return x if isinstance(x, (str, int, float, bool, type(None))) else str(x)


def say_dump(cluster):
    out = {}
    versions = lambda items: [{"spec": plain(i), "version": getattr(i, "version", None)} for i in items]
    out["apps.list"] = versions(cluster.apps.list())
    out["jobs.list"] = versions(cluster.jobs.list())
    out["webhooks.list"] = versions(cluster.webhooks.list())
    out["secrets.list"] = [plain(s) for s in cluster.secrets.list()]
    out["tokens.list"] = [plain(t) for t in cluster.tokens.list()]
    out["machines.list"] = [str(m.id) for m in cluster.machines.list()]
    out["volumes.list"] = [plain(v) for v in cluster.volumes.list()]
    out["history"] = {a.id: [plain(r) for r in cluster.apps.history(a.id)] for a in cluster.apps.list()}
    out["runs"] = [plain(r) for r in cluster.jobs.runs.list()]
    try:
        out["prices.get"] = plain(cluster.prices.get())
    except Exception as e:  # noqa: BLE001
        out["prices.get"] = f"{type(e).__name__}"
    try:
        out["machine_scale.get"] = plain(cluster.machine_scale.get())
    except Exception as e:  # noqa: BLE001
        out["machine_scale.get"] = f"{type(e).__name__}"
    print("SDKDUMP " + json.dumps(out, sort_keys=True, default=str))


with Cluster.from_env() as c:
    main(c, sys.argv[1])
