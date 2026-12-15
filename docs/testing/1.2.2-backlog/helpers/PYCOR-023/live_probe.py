#!/usr/bin/env python3
"""PYCOR-023 on a live cluster: the objects that real calls return are instances of the root names.

Runs in the client container, with the installed wheel (not the source tree) on PYTHONPATH:
    live client m2 env PYTHONPATH=/wheel python3 - < live_probe.py
Prints one `CALL` line per call (JSON) and one `SUMMARY` line. Each call is counted once, with its own text.
A call counts when it returns at least one object (a list must not be empty) and every object is an instance of the
class that the package root exports under the expected name, and `type(object) is root.<name>`.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import threading
import time

import nabedra_container_apps as root
from nabedra_container_apps import App, Cluster, Job, MachineScale, Price, PriceSheet, Secret, Volume, Webhook

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
where = os.path.dirname(os.path.realpath(root.__file__))
assert where.startswith("/wheel/"), f"package imported from {where}, not from the installed wheel"

TAG = os.urandom(2).hex()  # ids differ per run: a removed app leaves its local volume, and an id may only come back with adopt
WEB, DB, JOB, HOOK, KEY = (f"pycor023-{n}-{TAG}" for n in ("web", "db", "job", "hook", "key"))

RESULTS: list[dict[str, object]] = []


def objects_of(value: object) -> list[object]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def record(call: str, produce, expect: str, *, kind: str = "call") -> object:
    """Run `produce`, check what it returned against the root class named `expect`."""
    entry: dict[str, object] = {"call": call, "expect": expect, "kind": kind}
    value = None
    try:
        value = produce()
        objs = objects_of(value)
        cls = getattr(root, expect, None)
        entry["root_has_name"] = cls is not None
        entry["count"] = len(objs)
        entry["types"] = sorted({f"{type(o).__module__}.{type(o).__qualname__}" for o in objs})
        entry["instance"] = bool(objs) and cls is not None and all(isinstance(o, cls) for o in objs)
        entry["identity"] = bool(objs) and cls is not None and all(type(o) is cls for o in objs)
        entry["empty"] = not objs
        entry["ok"] = entry["instance"] and entry["identity"]
    except Exception as exc:  # noqa: BLE001
        entry.update(ok=False, error=f"{type(exc).__name__}: {str(exc)[:300]}")
    RESULTS.append(entry)
    print("CALL " + json.dumps(entry, sort_keys=True), flush=True)
    return value


def poll(produce, seconds: int = 90):
    """A usage row appears when the first metering interval has passed: ask again for up to `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        value = produce()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(5)


one_day = datetime.timedelta(days=1)


def main() -> int:
    print(f"package {where}  version {root.__version__}  python {sys.version.split()[0]}", flush=True)
    today = datetime.date.today()
    with Cluster.from_env() as cluster:
        record("cluster.status()", cluster.status, "ClusterStatus")
        resources = record("cluster.resources()", cluster.resources, "ClusterResources")
        if resources is not None:
            record("cluster.resources().capacity", lambda: resources.capacity, "Quantity", kind="attribute")
        record("cluster.metrics()", cluster.metrics, "Metrics")
        record("cluster.machines.list()", cluster.machines.list, "Machine")
        record("cluster.secrets.set(...)", lambda: cluster.secrets.set(KEY, "not-a-secret"), "SecretInfo")
        record("cluster.tokens.create(scope='read')", lambda: cluster.tokens.create(scope="read"), "Token")

        watch = record("cluster.watch()", lambda: cluster.watch(), "Watch")
        db = App(DB, image=IMAGE, port=6379, command=["httpd", "-f", "-p", "6379", "-h", "/tmp"])
        web = App(WEB, image=IMAGE, port=None, connects_to=[DB],
                  command=["sh", "-c", "while true; do echo hello; sleep 1; done"],
                  volumes={"/data": Volume("data", type="local", size="1Gi")})
        job = Job(JOB, image=IMAGE, command=["sh", "-c", "echo finished"])
        preview = record("cluster.deploy(db, web, job, dry_run=True)",
                         lambda: cluster.deploy(db, web, job, dry_run=True), "Preview")
        if preview is not None:
            record("preview.changes", lambda: list(preview.changes), "Change", kind="attribute")
            deployment = record("cluster.deploy(preview)", lambda: cluster.deploy(preview), "Deployment")
            if deployment is not None:
                record("deployment.wait_ready()", lambda: deployment.wait_ready(timeout="5m"), "DeploymentStatus")
                record("deployment.status()", deployment.status, "DeploymentStatus")

        record("cluster.apps.get('pycor023-web')", lambda: cluster.apps.get(WEB), "App")
        record("cluster.apps.list()", cluster.apps.list, "App")
        record("cluster.apps.status('pycor023-web')", lambda: cluster.apps.status(WEB), "AppStatus")
        record("cluster.apps.pods('pycor023-web')", lambda: cluster.apps.pods(WEB), "Pod")
        record("cluster.apps.history('pycor023-web')", lambda: cluster.apps.history(WEB), "Revision")
        record("cluster.apps.sources('pycor023-db')", lambda: cluster.apps.sources(DB), "Source")
        record("cluster.volumes.list()", cluster.volumes.list, "VolumeStatus")

        record("cluster.jobs.get('pycor023-job')", lambda: cluster.jobs.get(JOB), "Job")
        run = record("cluster.jobs.run('pycor023-job')", lambda: cluster.jobs.run(JOB), "JobRun")
        if run is not None:
            record("cluster.jobs.runs.wait(run.id)", lambda: cluster.jobs.runs.wait(run.id, timeout="5m"), "JobRun")
            record("cluster.jobs.runs.get(run.id)", lambda: cluster.jobs.runs.get(run.id), "JobRun")

            def log_lines():
                with cluster.jobs.runs.logs(run.id) as stream:
                    print("LOGSTREAM type " + f"{type(stream).__module__}.{type(stream).__qualname__}", flush=True)
                    return list(stream)

            record("cluster.jobs.runs.logs(run.id) elements", log_lines, "Log", kind="elements")

        def first_event():
            timer = threading.Timer(60, watch.close)
            timer.start()
            try:
                return next(iter(watch))
            finally:
                timer.cancel()
                watch.close()

        record("next(watch) after the deploy", first_event, "Event", kind="elements")

        # Declarations of the other kinds, in a second batch so that a refusal cannot hide the first results.
        sheet = PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")])
        scale = MachineScale(min=0, max=4)
        hook = Webhook(HOOK, url="https://hook.example.com/nca", events=["app.degraded"],
                       secret=Secret(KEY))
        record("cluster.deploy(sheet, scale, hook)", lambda: cluster.deploy(sheet, scale, hook), "Deployment")
        record("cluster.prices.get()", cluster.prices.get, "PriceSheet")
        record("cluster.machine_scale.get()", cluster.machine_scale.get, "MachineScaleStatus")
        record("cluster.webhooks.get('pycor023-hook')", lambda: cluster.webhooks.get(HOOK), "Webhook")
        record("cluster.webhooks.test('pycor023-hook')", lambda: cluster.webhooks.test(HOOK), "CheckResult")
        record("cluster.webhooks.deliveries('pycor023-hook')",
               lambda: cluster.webhooks.deliveries(HOOK), "Delivery")
        record("cluster.usage.query(...)", lambda: poll(lambda: cluster.usage.query(today - one_day, today + one_day)),
               "UsageRow")
        record("cluster.usage.costs(...)", lambda: poll(lambda: cluster.usage.costs(today - one_day, today + one_day)),
               "CostRow")
        if os.path.exists("/cert/cert.pem"):
            cert = record("cluster.certificates.add(cert.pem, key.pem)",
                          lambda: cluster.certificates.add("/cert/cert.pem", "/cert/key.pem"), "Certificate")
            record("cluster.certificates.list()", cluster.certificates.list, "Certificate")
            if cert is not None:
                record("cluster.certificates.get(cert.id)", lambda: cluster.certificates.get(cert.id), "Certificate")
                try:
                    cluster.certificates.remove(cert.id, force=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"CLEANUP {type(exc).__name__}: {str(exc)[:160]}", flush=True)

        for step in (lambda: cluster.apps.remove(WEB), lambda: cluster.apps.remove(DB),
                     lambda: cluster.jobs.remove(JOB),
                     lambda: cluster.webhooks.remove(HOOK), lambda: cluster.machine_scale.remove(),
                     lambda: cluster.prices.remove()):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - tidy-up only; the cluster is deleted afterwards
                print(f"CLEANUP {type(exc).__name__}: {str(exc)[:160]}", flush=True)

    counted = [r for r in RESULTS if r.get("ok") and r["kind"] == "call"]
    bad = [r["call"] for r in RESULTS if not r.get("ok") and not r.get("empty")]
    empty = [r["call"] for r in RESULTS if r.get("empty")]
    print("SUMMARY " + json.dumps({
        "calls_counted": len(counted), "distinct_calls": len({r["call"] for r in counted}),
        "root_types_seen": sorted({str(r["expect"]) for r in RESULTS if r.get("ok")}),
        "not_ok": bad, "empty_result": empty,
    }, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
