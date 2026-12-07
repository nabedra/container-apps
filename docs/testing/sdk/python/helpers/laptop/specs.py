"""Confirm SDK blueprint conversions with a deterministic specification corpus."""

from copy import deepcopy
from dataclasses import is_dataclass
import hashlib
import json
import os
from pathlib import Path
import pickle
import random
import sys
import tempfile
import time
from urllib.parse import urlsplit

import nabedra_container_apps as nca

sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from review_wire import answer, certificates, emit, endpoint


def every_field():
    cell = nca.Cell("spec-cell", labels={"site": "laptop"})
    selector = nca.MachineSelector(labels={"site": "laptop"}, architecture="x86_64")
    placement = nca.Placement("app", "spread", True, [cell.name], selector)
    requested = nca.Capacity(cpu=0.25, memory="96Mi", gpu=1, disk="2Gi")
    limited = nca.Capacity(cpu=2, memory="256Mi", gpu=2, disk="3Gi")
    resources = nca.Resources(cpu=0.5, memory="128Mi", gpu=1, disk="512Mi",
                              requests=requested, limits=limited)
    startup = nca.HealthCheck.tcp(8080, interval="250ms", timeout="250ms", retries=2)
    readiness = nca.HealthCheck.http("/ready", port=8080, interval="3s", timeout="750ms", retries=4)
    liveness = nca.HealthCheck.exec(["true"], interval="4s", timeout="2s", retries=5)
    lifecycle = nca.Lifecycle(on_start=["true"], on_drain="true", on_stop=["true"],
                              grace_period="3s", drain_timeout="17s")
    driver = nca.StorageDriver("local")
    volume = nca.Volume("data", type="persistent", scope="app", size="16Mi", driver=driver, retain=False)
    mount = nca.Mount("data", "/probe", read_only=True)
    metric = nca.Metric.custom("depth", 10)
    policy = nca.Autoscaling(0, 3, metrics=[metric, nca.Metric.cpu(0.5), nca.Metric.memory(0.75)],
                             cooldown="80s", idle_timeout="2m")
    diskless = nca.Pod("backend", "busybox:stable", replicas=0, ports=[8080])
    pod = nca.Pod("front", "busybox:stable", replicas=0, resources=resources, placement=placement,
                  command=["sleep"], args=["900"], env={"VALUE": "東京🙂"}, ports=[8080],
                  mounts=[mount], depends_on=["backend"], startup=startup, readiness=readiness,
                  liveness=liveness, lifecycle=lifecycle, autoscaling=policy)
    route = nca.Route("entry", "spec-review.invalid", "front:8080", https=False, path="/check")
    connection = nca.Connection("spec-app/front", "spec-app/backend", ports=[8080],
                                protocol="tcp", bidirectional=True, name="declared")
    job = nca.Job("task", "busybox:stable", command=["echo"], args=["hello"], env={"JOB": "ready"},
                  resources=nca.Resources(cpu=1, memory="24Mi", disk="12Mi"), mounts=[mount],
                  retries=2, timeout="5m")
    cron = nca.Cron("calendar", "0 0 29 2 *", "task", timezone="Europe/Madrid", concurrency="replace")
    auth = nca.Credentials(username="synthetic-registry-user", password=nca.Secret("spec-secret"))
    registry = nca.Registry("spec-registry", "https://registry.invalid", auth=auth)
    webhook = nca.Webhook("events", "https://receiver.invalid/hook", ["pod.ready"], nca.Secret("spec-secret"))
    expansion = nca.Webhook("expand", "https://receiver.invalid/expand", ["capacity.requested"])
    shrink = nca.Webhook("shrink", "https://receiver.invalid/shrink", ["machine.idle"])
    fleet = nca.MachineAutoscaling("workers", cell.name, min_machines=0, max_machines=6,
                                  idle_timeout="40m", on_expand=expansion, on_shrink=shrink)
    role = nca.Role("fixture-observer", permissions=["apps.read"])
    app = nca.App("spec-app", pods=[diskless, pod], volumes=[volume], routes=[route],
                  jobs=[job], crons=[cron], env={"PROFILE": "fixture"}, secrets={"APP_SECRET": "spec-secret"},
                  placement=placement, resources=nca.Capacity(cpu=3, memory="1Gi", gpu=2, disk="4Gi"))
    bp = nca.Blueprint(cells=[cell], apps=[app], connections=[connection], registries=[registry],
                       webhooks=[webhook], autoscaling=[fleet])
    specs = [bp, cell, app, pod, placement, selector, resources, requested, startup, lifecycle,
             registry, connection, route, volume, driver, mount, policy, metric, fleet, webhook, job, cron, role]
    return bp, specs


def input_documents():
    full, _ = every_field()
    docs = [nca.Blueprint(), full]
    for seed in range(1, 11):
        rng = random.Random(seed)
        size = rng.randint(1, 20)
        docs.append(nca.Blueprint(apps=[
            nca.App(f"seed-{seed}-{i}", env={"NUM": str(rng.getrandbits(31))},
                    pods=[nca.Pod("worker", "busybox:stable", replicas=0, resources=nca.Resources(
                        cpu=rng.choice([0, 1, 0.1, 0.002, 2]), memory=rng.choice(["8Mi", "13Mi", "1Gi"]),
                    ))])
            for i in range(size)
        ]))
    return docs


def local_specs():
    blueprint, samples = every_field()
    for spec in samples:
        assert is_dataclass(spec), type(spec)
        assert spec == deepcopy(spec), type(spec)
        assert spec == pickle.loads(pickle.dumps(spec)), type(spec)
    blueprint.validate()
    events = []
    auditing = True
    observed = {"open", "subprocess.Popen", "os.system", "_thread.start_new_thread"}

    def hook(event, _):
        if auditing and (event.startswith("socket.") or event in observed):
            events.append(event)

    # Warm normal module imports and value codecs before isolating the spec work.
    nca.Blueprint.from_dict(blueprint.to_dict()).validate()
    sys.addaudithook(hook)
    begun = time.monotonic()
    for _ in range(1000):
        candidate = every_field()[0]
        wire = candidate.to_dict()
        assert candidate == nca.Blueprint.from_dict(wire).validate()
    for i in range(200):
        try:
            if i % 2:
                nca.Resources(cpu=-1)
            else:
                nca.Lifecycle(grace_period="not a duration")
        except nca.ValidationError:
            pass
        else:
            raise AssertionError("an invalid spec was constructed")
    auditing = False
    emit("PYCOR-007", dataclass_samples=[type(spec).__name__ for spec in samples],
         corpus_iterations=1000, invalid_iterations=200, events=events[:20],
         event_count=len(events), elapsed_s=round(time.monotonic() - begun, 4))
    assert not events, events[:20]


def compare_validation():
    cases = []
    for seed in range(20):
        workload = nca.Pod("work", "busybox:stable", replicas=0, ports=[8080],
                           resources=nca.Resources(cpu=0.1, memory="24Mi"),
                           readiness=nca.HealthCheck.tcp(8080))
        bp = nca.Blueprint(apps=[nca.App(f"validate-{seed}", pods=[workload])])
        cases.append((f"valid-{seed}", bp.to_dict()))
    for path, values in (
        (("name",), ("", "Bad", "bad_", "9bad", "x" * 64, "-leading", "trailing-")),
        (("replicas",), (-1, 100001, 5_000_000, {"shape": "bad"})),
        (("image",), ("", " ", "name with spaces")),
        (("resources", "cpu"), (-1.0, -0.5, "invalid")),
        (("resources", "memory"), ("8GB2", "-1Mi", "zero", "1.5 MiB", "MB")),
        (("readiness", "interval"), ("0s", "-5s", "10x", "5", "1 sec", "years")),
        (("readiness", "timeout"), ("0s", "-5s", "10x", "5")),
        (("readiness", "retries"), (0, -1, "invalid")),
        (("readiness", "port"), (-1, 0, 65536, "bad", [])),
    ):
        for value in values:
            doc = deepcopy(cases[0][1])
            row = doc["apps"][0]["pods"][0]
            for name in path[:-1]:
                row = row[name]
            row[path[-1]] = value
            cases.append((f"apps[0].pods[0].{'.'.join(path)}", doc))
    assert len(cases) == 60

    auditing = False
    socket_events = []

    def hook(event, _):
        if auditing and event in ("socket.connect", "socket.getaddrinfo"):
            socket_events.append(event)

    sys.addaudithook(hook)
    with nca.Cluster.connect(os.environ["NCA_ENDPOINTS"].split(","), nca.Credentials.from_token(
        os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"]
    )) as cluster:
        disagreements = []
        for index, (field, payload) in enumerate(cases):
            auditing = True
            try:
                nca.Blueprint.from_dict(payload).validate()
            except nca.ValidationError as e:
                client = e.message
            else:
                client = None
            finally:
                auditing = False
            try:
                cluster._transport.request("POST", "/v1/blueprint/plan", payload)
            except nca.ValidationError as e:
                server = e.message
            else:
                server = None
            if bool(client) != bool(server):
                disagreements.append(index)
            emit("PYCOR-006", index=index, field=field, client_error=client, server_error=server,
                 agreement=bool(client) == bool(server))
        assert not socket_events
        emit("PYCOR-006", valid_twins=20, altered_documents=40, socket_events=0, disagreement_rows=disagreements)
        assert not disagreements, disagreements


def roundtrips():
    docs = input_documents()
    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        path = Path(work) / "blueprint.json"
        expected = [doc.to_dict() for doc in docs]
        active = expected[0]

        def script(req):
            route = urlsplit(req.path).path
            if route == "/v1/status":
                return answer({"id": "cluster", "name": "scripted", "revision": 0, "voters": ["m1"]})
            if route == "/v1/machines":
                return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
            if route == "/v1/blueprint":
                return answer(active if req.method == "GET" else {"revision": 1})
            return answer({}, 404)

        checks = []
        with endpoint(cert, script) as (address, requests):
            creds = nca.Credentials.from_token("local-specs-fixture", ca=str(cert[0]))
            with nca.Cluster.connect([f"https://{address}"], creds) as cluster:
                for i, doc in enumerate(docs):
                    active = expected[i]
                    doc.validate()
                    assert nca.Blueprint.from_dict(active) == doc
                    if i == 1:
                        assert active["apps"][0]["pods"][1]["lifecycle"]["drain_timeout"] == "17s"
                    doc.save(path)
                    assert nca.Blueprint.load(path) == doc
                    first = len(requests)
                    cluster.apply(doc)
                    assert requests[first].method == "PUT" and requests[first].json() == active
                    assert cluster.blueprint.get() == doc
                    assert len(requests) == first + 2
                    checks.append({"app_count": len(doc.apps), "sha256": hashlib.sha256(
                        json.dumps(active, sort_keys=True, ensure_ascii=False).encode()).hexdigest()})
        emit("PYCOR-005", documents=checks, file_roundtrips=12, standalone_roundtrips=12,
             unchanged_wire_puts=12, unchanged_wire_gets=12)

    if "with-live" not in sys.argv:
        return
    with nca.Cluster.connect(os.environ["NCA_ENDPOINTS"].split(","), nca.Credentials.from_token(
        os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"]
    )) as cluster:
        fixture = docs[1]
        cluster.secrets.set("spec-secret", "synthetic-only")
        cluster.apply(fixture)
        try:
            seen = cluster.blueprint.get()
            expected_app = fixture.apps[0]
            actual_app = next(app for app in seen.apps if app.name == expected_app.name)
            expected_json = expected_app.to_dict()
            actual_json = actual_app.to_dict()
            # This fixture is additive. Compare every field belonging to the applied app.
            equal = expected_json == actual_json
            expected_document = fixture.to_dict()
            returned_document = seen.to_dict()
            # Compare the rest of the fixture by record identity. The fleet
            # already has operator-created cells needed for placement checks.
            fixture_document = {key: value for key, value in returned_document.items()
                                if key in expected_document and not isinstance(value, list)}
            for key, value in expected_document.items():
                if isinstance(value, list):
                    names = {row["name"] for row in value}
                    fixture_document[key] = [row for row in returned_document[key]
                                             if row["name"] in names]
            document_equal = expected_document == fixture_document
            mismatched_sections = sorted(key for key in expected_document
                                         if expected_document[key] != fixture_document.get(key))
            req_cpu = expected_json["pods"][1]["resources"]["limits"]["cpu"]
            got_cpu = actual_json["pods"][1]["resources"]["limits"]["cpu"]
            emit("PYCOR-005", deployed_app_equal=equal, compared_app_fields=sorted(expected_json),
                 full_fixture_equal=document_equal, compared_sections=sorted(expected_document),
                 mismatched_sections=mismatched_sections)
            emit("PYCOR-008", sample_field="spec-app/front resources.limits.cpu",
                 requested_value=req_cpu, requested_type=type(req_cpu).__name__,
                 returned_value=got_cpu, returned_type=type(got_cpu).__name__)
        finally:
            cluster.apps.delete("spec-app")
            cluster.connections.delete("declared")
            cluster.autoscaling.delete("workers")
            cluster.webhooks.delete("events")
            cluster.registries.delete("spec-registry")
            cluster.secrets.delete("spec-secret")
            cluster.cells.delete("spec-cell")


if __name__ == "__main__":
    {"local": local_specs, "roundtrip": roundtrips, "validation": compare_validation}[sys.argv[2]]()

