"""Directed installed SDK checks on an isolated three-voter fleet."""

import asyncio
from collections import Counter
import hashlib
import http.client
from itertools import islice
import json
from pathlib import Path
import math
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch
import uuid

import nabedra_container_apps as nca
from nabedra_container_apps.transport import Transport

sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from review_wire import Reply, answer, certificates, emit, endpoint


ENDPOINTS = os.environ["NCA_ENDPOINTS"].split(",")
TOKEN = os.environ["NCA_TOKEN"]
CA = os.environ["NCA_CA"]
TAG = "sdk-review-" + uuid.uuid4().hex[:6]


def connect():
    return nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(TOKEN, ca=CA), timeout=12)


def direct(method, path, body=None, headers=None):
    addr = urlsplit(ENDPOINTS[0])
    tls = ssl.create_default_context(cafile=CA)
    wire = http.client.HTTPSConnection(addr.hostname, addr.port, timeout=12, context=tls)
    try:
        wire.request(method, path, body, {"Authorization": f"Bearer {TOKEN}", **(headers or {})})
        response = wire.getresponse()
        return response.status, response.read()
    finally:
        wire.close()


def forward_admin(request):
    headers = {name: request.headers[name] for name in ("If-Match", "Idempotency-Key", "Content-Type")
               if name in request.headers}
    status, body = direct(request.method, request.path, request.body or None, headers)
    return Reply(status, body, close=True)


def curl_pages(path, query):
    def get_page(params):
        url = ENDPOINTS[0] + path + "?" + urlencode(params)
        configuration = f"url = {json.dumps(url)}\nheader = {json.dumps('Authorization: Bearer ' + TOKEN)}\n"
        proc = subprocess.run(
            ["curl", "-q", "--fail", "--silent", "--show-error", "--max-time", "12",
             "--cacert", CA, "--config", "-"],
            input=configuration, text=True, capture_output=True, check=True, timeout=15,
        )
        return json.loads(proc.stdout)

    yield from walk_pages(get_page, query)


def walk_pages(get_page, query):
    query = dict(query)
    while True:
        response = get_page(query)
        yield from response["items"]
        token = response.get("next_page_token")
        if not token:
            break
        query["page_token"] = token


def page_check(make_result, trace, path, raw_items, get_key):
    def observed_queries():
        return [parse_qs(urlsplit(req.path).query) for req in trace if urlsplit(req.path).path == path]

    assert not observed_queries(), "setup unexpectedly read the measured route"
    result = make_result()
    assert not observed_queries(), "collection creation fetched a page"
    iterator = iter(result)
    first = next(iterator)
    assert len(observed_queries()) == 1, "first item caused more than one page read"
    prefix = [first, *islice(iterator, 4)]
    assert len(prefix) == 5 and len(observed_queries()) == 1
    found = [get_key(item) for item in result]
    queries = observed_queries()
    limits = [int(params["limit"][0]) for params in queries]
    observed_tokens = [bool(params.get("page_token")) for params in queries]
    expected = raw_items(limits[0])
    assert len(found) == len(set(found)) == 250, (len(found), len(set(found)))
    assert found == expected, "SDK response order differs from raw pages"
    assert limits == [limits[0]] * math.ceil(250 / limits[0])
    assert observed_tokens == [False, True, True]
    assert len(result) == 250 and [get_key(item) for item in result] == expected
    assert observed_queries() == queries
    return {"path": path, "before_iteration": 0, "after_first": 1, "after_five": 1,
            "requests_after_full": len(queries), "requests_after_replay": len(observed_queries()),
            "limits": limits, "continuations": observed_tokens, "distinct_items": len(set(found)),
            "order_sha256": hashlib.sha256(json.dumps(found).encode()).hexdigest()}


def paging():
    # Environment owns this cluster. Each run uses fresh resource identifiers.
    started = time.monotonic()
    with connect() as cluster:
        current_secrets = list(cluster.secrets.list())
        assert not current_secrets, "250-item fixture needs a separate empty secret list"
        events = list(cluster.events.list())
        cursor = events[-1].cursor if events else None
        for index in range(250):
            cluster.secrets.set(f"{TAG}-{index:03}", "synthetic-page-value")
            cluster.apps.create(nca.App(f"{TAG}-{index:03}"))
    emit("PYCOR-013", fixture_secrets=250, fixture_app_events=250,
         setup_seconds=round(time.monotonic() - started, 4))
    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)

        def forward(req):
            status, body = direct(req.method, req.path)
            return Reply(status, body)

        choices = (
            ("/v1/secrets", lambda c: c.secrets.list(), {}, lambda item: item.name, "name"),
            ("/v1/events", lambda c: c.events.list(types=[nca.EventType.APP_CREATED], cursor=cursor),
             {"types": nca.EventType.APP_CREATED, **({"cursor": cursor} if cursor is not None else {})},
             lambda item: item.cursor, "cursor"),
        )
        for path, get_result, raw_params, key, key_name in choices:
            with endpoint(cert, forward) as (address, trace):
                with nca.Cluster.connect([f"https://{address}"],
                                         nca.Credentials.from_token(TOKEN, ca=str(cert[0]))) as measured:
                    def raw_values(limit):
                        return [item[key_name] for item in curl_pages(path, {**raw_params, "limit": limit})]

                    record = page_check(lambda: get_result(measured), trace, path, raw_values, key)
                    emit("PYCOR-013", **record)

        original = Transport.paginate

        def eager(self, *args, **kwargs):
            result = original(self, *args, **kwargs)
            len(result)
            return result

        with endpoint(cert, forward) as (address, trace):
            with nca.Cluster.connect([f"https://{address}"],
                                     nca.Credentials.from_token(TOKEN, ca=str(cert[0]))) as measured:
                with patch.object(Transport, "paginate", eager):
                    try:
                        page_check(measured.secrets.list, trace, "/v1/secrets", None, None)
                    except AssertionError as error:
                        assert str(error) == "collection creation fetched a page"
                        emit("PYCOR-013", altered_transport_rejected=str(error))
                    else:
                        raise AssertionError("eager paging control escaped")


def eager_negative_control():
    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)

        def forward(req):
            status, body = direct(req.method, req.path)
            return Reply(status, body)

        with endpoint(cert, forward) as (address, trace):
            with nca.Cluster.connect([f"https://{address}"],
                                     nca.Credentials.from_token(TOKEN, ca=str(cert[0]))) as measured:
                try:
                    page_check(measured.secrets.list, trace, "/v1/secrets", None, None)
                except AssertionError as error:
                    assert str(error) == "collection creation fetched a page"
                    requests = sum(urlsplit(req.path).path == "/v1/secrets" for req in trace)
                    assert requests == 3, requests
                    emit("PYCOR-013", altered_installed_wheel_rejected=str(error), requests_before_iteration=requests)
                else:
                    raise AssertionError("eager paging control escaped")


def paging_boundaries():
    counts = (201, 200, 101, 100, 99, 1, 0)
    with connect() as writer, tempfile.TemporaryDirectory() as work:
        names = sorted(secret.name for secret in writer.secrets.list())
        assert len(names) >= counts[0]
        events = list(writer.events.list(types=[nca.EventType.APP_CREATED]))
        assert len(events) > counts[0]
        cert = certificates(work)

        def forward(req):
            status, body = direct(req.method, req.path)
            return Reply(status, body)

        def page_count(trace, path):
            return [parse_qs(urlsplit(req.path).query) for req in trace if urlsplit(req.path).path == path]

        with endpoint(cert, forward) as (address, trace):
            with nca.Cluster.connect([f"https://{address}"],
                                     nca.Credentials.from_token(TOKEN, ca=str(cert[0]))) as measured:
                for n in counts:
                    while len(names) > n:
                        writer.secrets.delete(names.pop())
                    secret_start = len(trace)
                    found = [secret.name for secret in measured.secrets.list()]
                    assert found == names, (n, found, names)
                    secret_pages = page_count(trace[secret_start:], "/v1/secrets")
                    cursor = events[-n-1].cursor
                    event_start = len(trace)
                    observed = [event.cursor for event in measured.events.list(
                        types=[nca.EventType.APP_CREATED], cursor=cursor,
                    )]
                    expected = [entry.cursor for entry in events[-n:]] if n else []
                    assert observed == expected, (observed, expected)
                    event_pages = page_count(trace[event_start:], "/v1/events")
                    for endpoint_name, pages in (("secrets", secret_pages), ("events", event_pages)):
                        limits = [int(q["limit"][0]) for q in pages]
                        assert limits and set(limits) == {100}
                        expected_requests = max(1, math.ceil(n / limits[0]))
                        assert len(pages) in {expected_requests, expected_requests + (n > 0 and n % limits[0] == 0)}
                        emit("PYEDGE-008", items=n, collection=endpoint_name, requests=len(pages),
                             limits=limits, no_duplicates=True, ordered=True)


def job_handle_case():
    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)

        def script(req):
            path = urlsplit(req.path).path
            if path == "/v1/status":
                return answer({"id": "cluster", "name": "local fixture", "revision": 0, "voters": ["m1"]})
            if path == "/v1/machines":
                return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
            if path == "/v1/apps/app":
                return answer({"name": "app"})
            if path == "/v1/apps/app/jobs" and req.method == "POST":
                return answer({"id": "r-42", "job": "fixture-job", "state": "pending"})
            if path == "/v1/apps/app/jobs/r-42":
                return answer({"id": "r-42", "job": "fixture-job", "state": "succeeded"})
            return answer({"error": {"code": "not_found", "message": "unexpected target",
                                     "request_id": "job-fixture"}}, 404)

        with endpoint(cert, script) as (address, trace):
            with nca.Cluster.connect([f"https://{address}"], nca.Credentials.from_token("local-job-fixture", ca=str(cert[0]))) as cluster:
                run = cluster.apps.get("app").jobs.create(nca.Job("fixture-job", "busybox:stable"))
                assert run.id == "r-42"
                assert run.status().state == "succeeded"
                assert trace[-1].path == "/v1/apps/app/jobs/r-42"
                emit("PYCOR-021", scripted_id=run.id, request=trace[-1].path)


def jobs():
    started = time.monotonic()
    job_handle_case()
    with connect() as cluster:
        cluster.apply(nca.Blueprint(apps=[nca.App(
            TAG, jobs=[nca.Job("scheduled", "busybox:stable", command=["true"])],
            crons=[nca.Cron("calendar", "0 0 29 2 *", "scheduled")],
        )]))
        try:
            app = cluster.apps.get(TAG)
            runs = [app.jobs.create(nca.Job(f"manual-{i}", "busybox:stable", command=["true"]))
                    for i in range(3)]
            ids = [run.id for run in runs]
            assert len(set(ids)) == 3 and all(ids)
            counts = Counter(run.id for run in app.jobs.list())
            emit("PYCOR-021", phase="list", created_run_ids=ids, count_by_run_id=dict(counts))
            assert all(counts[ident] == 1 for ident in ids), counts
            results = {}
            for run in runs:
                run.wait(timeout="75s")
                assert run.status().state == app.jobs.get(run.id).state
                results[run.id] = run.state
            retrying = app.jobs.create(nca.Job("retrying", "busybox:stable", retries=1, command=["false"]))
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                status = retrying.status()
                if status.raw.get("attempt") == 2 and status.state == "failed":
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("two attempts did not complete in the live test")

            expected_ids = sorted(ids + [retrying.id])
            raw = list(curl_pages(f"/v1/apps/{TAG}/job-runs", {"limit": 1}))
            assert [entry["id"] for entry in raw] == expected_ids
            second = next(entry for entry in raw if entry["id"] == retrying.id)
            assert (second["attempt"], second["state"], second["job"]) == (2, "failed", "retrying")
            assert [run.id for run in app.jobs.list()] == expected_ids
            specs = list(curl_pages(f"/v1/apps/{TAG}/jobs", {"limit": 1}))
            assert {spec["name"] for spec in specs} == {"scheduled", "manual-0", "manual-1", "manual-2", "retrying"}
            emit("PYCOR-021", phase="page", live_run_ids=ids, count_by_run_id=dict(counts),
                 states=results, ordered_raw_ids=expected_ids, raw_limit=1,
                 latest_attempt=2, list_shape="run id, attempt, state, job", original_spec_rows=len(specs),
                 elapsed_s=round(time.monotonic() - started, 4))
        finally:
            cluster.apps.delete(TAG)


def cron_history():
    with connect() as cluster:
        cluster.apply(nca.Blueprint(apps=[nca.App(
            TAG, jobs=[nca.Job("scheduled", "busybox:stable", command=["true"])],
            crons=[nca.Cron("calendar", "0 0 29 2 *", "scheduled")],
        )]))
        try:
            app = cluster.apps.get(TAG)
            run = app.crons.run("calendar")
            run.wait(timeout="75s")
            from_sdk = [entry.id for entry in app.crons.history("calendar")]
            raw = list(curl_pages(f"/v1/apps/{TAG}/crons/calendar/history", {"limit": 100}))
            from_curl = [entry.get("run") for entry in raw]
            assert from_sdk == from_curl
            emit("PYCOR-021", phase="manual_cron", manual_run_id=run.id, state=run.state,
                 raw_history_ids=from_curl, sdk_history_ids=from_sdk)
            assert run.id in from_sdk, "completed manual cron run absent from history"
        finally:
            cluster.apps.delete(TAG)


def root_imports():
    plan = Path(sys.argv[3]).read_text(encoding="utf-8")
    reference = plan.split("## SDK reference", 1)[1].split("```python", 1)[1].split("```", 1)[0]
    without_states = "\n".join(line for line in reference.splitlines() if not line.startswith("# instance states:"))
    candidates = set(re.findall(r"\b[A-Z][a-z][A-Za-z]+\b", without_states))
    expected_names = sorted(candidates - {"True", "False", "None", "Iterator"})
    scope_lines = [line for line in reference.splitlines() if line.startswith(
        ("# daemon:", "# cell:", "# pod:", "# volume:", "# blueprint:"),
    )]
    event_names = {}
    for line in scope_lines:
        for scope, events in re.findall(r"([a-z]+): ([a-z ]+?)(?=  |$)", line):
            for event in events.split():
                event_names[f"{scope}_{event}".upper()] = f"{scope}.{event}"
    excluded = {"Snapshot", "Network", "Bootstrap", "Daemon", "Topology", "Gossip", "Consensus"}
    assert len(event_names) == 49, event_names
    code = (
        "import json; import nabedra_container_apps as nca; "
        "names, events, excluded = json.loads(input()); "
        "assert all(n in nca.__all__ and hasattr(nca,n) for n in names); "
        "assert not any(hasattr(nca,n) for n in excluded); "
        "assert set(nca.EventType.ALL)==set(events.values()); "
        "assert all(getattr(nca.EventType,k)==v for k,v in events.items()); "
        "assert all(getattr(__import__('nabedra_container_apps', fromlist=[n]),n) is getattr(nca,n) "
        "for n in names); print('fresh interpreter matched the root and event constants')"
    )
    run = subprocess.run(
        [sys.executable, "-I", "-c", code],
        input=json.dumps([expected_names, event_names, sorted(excluded)]), text=True, capture_output=True, timeout=15,
    )
    emit("PYCOR-023", root_names=expected_names, event_constants=event_names, excluded=sorted(excluded),
         interpreter_exit=run.returncode)
    if "negative" in sys.argv[4:]:
        assert run.returncode != 0 and "AssertionError" in run.stderr, run.stderr
        return
    assert run.returncode == 0, run.stderr
    with connect() as cluster:
        spec = nca.Blueprint(apps=[nca.App(TAG, pods=[nca.Pod("test", "busybox:stable", replicas=0)])])
        revision = cluster.apply(spec)
        try:
            app = cluster.apps.get(TAG)
            pod = app.pods.get("test")
            machine = next(iter(cluster.machines.list()))
            instances = {
                "status": (cluster.status(), nca.ClusterStatus),
                "resources": (cluster.resources(), nca.ClusterResources),
                "plan": (cluster.plan(spec), nca.Plan),
                "blueprint.get": (cluster.blueprint.get(), nca.Blueprint),
                "apply": (revision, nca.Revision),
                "apps.get": (app, nca.AppHandle),
                "app.pods.get": (pod, nca.PodHandle),
                "machines.list": (machine, nca.MachineHandle),
                "app.status": (app.status(), nca.AppStatus),
                "pod.status": (pod.status(), nca.PodStatus),
                "machine.status": (machine.status(), nca.MachineStatus),
                "events.list": (next(iter(cluster.events.list())), nca.Event),
            }
            assert all(isinstance(value, cls) for value, cls in instances.values())
            emit("PYCOR-023", live_return_types={call: type(value).__name__ for call, (value, _) in instances.items()})
        finally:
            cluster.apps.delete(TAG)


def profiles():
    negative = "negative" in sys.argv[3:]

    def machine(*args):
        return subprocess.run(
            ["docker", "exec", os.environ["NCA_REVIEW_PREFIX"] + "-m1", *args],
            stdout=subprocess.DEVNULL, check=True, timeout=20,
        )

    def secondary_value(profile_file):
        text = profile_file.read_text(encoding="utf-8")
        start = re.search(r'^    "p2": ', text, re.MULTILINE).end()
        _, end = json.JSONDecoder().raw_decode(text, start)
        return text[start:end].encode("utf-8")

    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home, "XDG_CONFIG_HOME": ""}):
        profile_file = Path(home) / ".config/nca/contexts.json"
        with connect() as cluster:
            expected_id = cluster.status().id
            cluster.save_profile("p1")
            cluster.save_profile("p2")
            before = secondary_value(profile_file)
            machine("systemctl", "stop", "nca")
            code = (
                "from nabedra_container_apps import Cluster; "
                "c=Cluster.load_profile('p1'); print(c.status().id); c.disconnect()"
            )
            try:
                child = subprocess.run([sys.executable, "-I", "-c", code], env={"HOME": home},
                                       capture_output=True, text=True, timeout=40)
                if negative:
                    endpoints = json.loads(profile_file.read_bytes())["contexts"]["p1"]["endpoints"]
                    assert endpoints == ENDPOINTS[:1]
                    assert child.returncode != 0 and "TransportError" in child.stderr
                    emit("PYCOR-003", altered_installed_wheel_rejected=True, stored_endpoints=len(endpoints),
                         child_process_exit=child.returncode)
                    return
                child.check_returncode()
                assert child.stdout.strip() == expected_id
                assert nca.Credentials.load("p1") == nca.Credentials.from_token(
                    TOKEN, ca=Path(CA).read_text(encoding="utf-8"),
                )
                profile = profile_file.read_bytes()
                stripped = json.loads(profile)
                stripped["contexts"]["p1"]["endpoints"] = ENDPOINTS[:1]
                profile_file.write_text(json.dumps(stripped), encoding="utf-8")
                try:
                    old = subprocess.run([sys.executable, "-I", "-c", code], env={"HOME": home},
                                         capture_output=True, text=True, timeout=40)
                    assert old.returncode != 0 and "TransportError" in old.stderr
                finally:
                    profile_file.write_bytes(profile)
            finally:
                machine("systemctl", "start", "nca")
            read = cluster.tokens.create("read")
            try:
                with nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(read.token, ca=CA)) as replacement:
                    replacement.save_profile("p1")
                after = secondary_value(profile_file)
                assert before == after
                assert nca.Credentials.load("p1").token == read.token
                context_inventory = subprocess.run([os.environ["NCA_CLI"], "--json", "context", "list"],
                                                   env={"HOME": home}, check=True, capture_output=True,
                                                   text=True, timeout=15)
                entries = json.loads(context_inventory.stdout)
                if isinstance(entries, dict):
                    entries = entries.get("items", entries.get("contexts", []))
                assert {"p1", "p2"} <= {row["name"] for row in entries}, entries
                emit("PYCOR-003", fresh_process_same_cluster=True, stopped_first_endpoint=True,
                     full_profile_recovered=True, cli_context_names=sorted(row["name"] for row in entries),
                     secondary_sha256=hashlib.sha256(after).hexdigest(),
                     first_endpoint_only_profile_control_exit=old.returncode)
            finally:
                cluster.tokens.revoke(read.id)


def blueprint_wire():
    planned_sizes = [0, 1, 1, 1, 1, 50, 50, 0, 50, 50]
    operations = ("create", "update", "delete", "keep")
    plans = [[{"action": operations[(iteration + index) % len(operations)], "kind": "pod",
               "name": f"wire/pod-{index}", "diff": {"marker": iteration, "index": index}}
              for index in range(size)] for iteration, size in enumerate(planned_sizes)]
    blueprint = nca.Blueprint(apps=[nca.App("wire", pods=[nca.Pod("work", "busybox:stable", replicas=0)])])
    queued = iter(plans)

    def script(req):
        path = urlsplit(req.path).path
        if path == "/v1/status":
            return answer({"id": "cluster", "name": "local fixture", "revision": 12, "voters": ["m1"]})
        if path == "/v1/machines":
            return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
        if path == "/v1/blueprint/plan" and req.method == "POST":
            return answer({"revision": 12, "changes": next(queued)})
        if path == "/v1/blueprint" and req.method == "PUT":
            return answer({"revision": 17})
        if path == "/v1/blueprint/rollback" and req.method == "POST":
            return answer({"revision": 23})
        if path == "/v1/blueprint/diff/4" and req.method == "GET":
            return answer({"revision": 12, "changes": []})
        return answer({}, 404)

    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        with endpoint(cert, script) as (address, requests):
            with nca.Cluster.connect([f"https://{address}"],
                                     nca.Credentials.from_token("local-blueprint-fixture", ca=str(cert[0]))) as cluster:
                before = len(requests)
                for expected in plans:
                    changes = cluster.plan(blueprint).changes
                    found = [{"action": x.action, "kind": x.kind, "name": x.name, "diff": x.diff} for x in changes]
                    assert expected == found
                assert [(r.method, r.path, r.json()) for r in requests[before:]] == [
                    ("POST", "/v1/blueprint/plan", blueprint.to_dict()) for _ in plans
                ]
                emit("PYCOR-009", request_count=len(requests) - before, plan_sizes=planned_sizes,
                     decoded_actions=operations, matching_changes=sum(planned_sizes))

                sent = []
                for expected_revision in (None, 12):
                    for prune in (False, True):
                        rev = cluster.apply(blueprint, expected_revision=expected_revision, prune=prune)
                        assert rev.revision == 17
                        request = requests[-1]
                        assert request.method == "PUT" and request.json() == blueprint.to_dict()
                        parts = urlsplit(request.path)
                        assert parts.path == "/v1/blueprint"
                        assert parse_qs(parts.query) == ({"prune": ["1"]} if prune else {})
                        header = str(expected_revision) if expected_revision else None
                        assert request.headers.get("If-Match") == header
                        sent.append({"prune": prune, "if_match": header, "returned_revision": rev.revision})
                assert len(requests) == before + len(plans) + 4
                emit("PYCOR-010", combinations=sent)

                before = len(requests)
                for expected_revision in (None, 12):
                    rev = cluster.blueprint.rollback(4, expected_revision=expected_revision)
                    assert rev.revision == 23
                    request = requests[-1]
                    assert request.method == "POST" and request.path == "/v1/blueprint/rollback"
                    assert request.json() == {"revision": 4}
                    assert request.headers.get("If-Match") == (str(expected_revision) if expected_revision else None)
                assert cluster.blueprint.diff(4).changes == []
                assert [(r.method, r.path) for r in requests[before:]] == [
                    ("POST", "/v1/blueprint/rollback"), ("POST", "/v1/blueprint/rollback"),
                    ("GET", "/v1/blueprint/diff/4"),
                ]
                emit("PYCOR-011", wire_request_count=3, rollback_headers=[None, "12"],
                     requested_revision=4, returned_revision=23, diff_request="GET")


def blueprint_live():
    with connect() as cluster:
        original = cluster.blueprint.get()
        try:
            unready = nca.Pod("unready", "busybox:stable", command=["sleep", "90"],
                              readiness=nca.HealthCheck.tcp(43210, interval="1s"))
            start = time.monotonic()
            answered = cluster.apply(nca.Blueprint(apps=[nca.App(TAG, pods=[unready])]))
            elapsed = time.monotonic() - start
            assert elapsed < 5
            handler = cluster.apps.get(TAG).pods.get("unready")
            states = [str(x.status) for x in handler.instances()]
            assert all(state not in ("Ready", "Running") for state in states), states
            emit("PYCOR-010", unready_apply_s=elapsed, committed_revision=answered.revision,
                 following_replica_states=states)
            cluster.apps.delete(TAG)

            desired = original.to_dict()
            snapshots = []
            revisions = []
            for idx in range(5):
                app = nca.App(TAG, env={"FIXTURE_GENERATION": str(idx)})
                document = nca.Blueprint.from_dict({**desired, "apps": [*desired["apps"], app.to_dict()]})
                revision = cluster.apply(document)
                revisions.append(revision.revision)
                snapshots.append(cluster.blueprint.get())
            history = [revision.revision for revision in cluster.blueprint.history()]
            assert [item for item in history if item in revisions] == revisions
            assert cluster.blueprint.rollback(revisions[1]).revision == revisions[-1] + 1
            restored = cluster.blueprint.get()
            assert restored == snapshots[1], "complete rollback snapshot differs from original applied readback"
            try:
                cluster.blueprint.rollback(revisions[-1] + 100)
            except nca.NotFoundError as error:
                assert error.request_id
            else:
                raise AssertionError("rollback to missing history unexpectedly succeeded")
            emit("PYCOR-011", ordered_revisions=revisions, rolled_back_to=revisions[1],
                 returned_revision=revisions[-1] + 1, full_blueprint_equal=True, unknown_revision_not_found=True)
        finally:
            if any(app.name == TAG for app in cluster.apps.list()):
                cluster.apps.delete(TAG)


def idle_restarts():
    credentials = nca.Credentials.from_token(TOKEN, ca=CA)
    sample = []
    with nca.Cluster.connect(ENDPOINTS, credentials, timeout=5) as cluster:
        expected = cluster.status().id
        for _ in range(20):
            assert cluster.status().id == expected
            target = cluster._transport._preferred
            proc = subprocess.run(
                ["docker", "exec", os.environ["NCA_REVIEW_PREFIX"] + f"-m{target + 1}", "nca", "restart"],
                stdout=subprocess.DEVNULL, check=True, timeout=20,
            )
            assert proc.returncode == 0
            start = time.monotonic()
            assert cluster.status().id == expected
            elapsed = time.monotonic() - start
            assert elapsed < 35, elapsed
            sample.append({"target": target + 1, "next_endpoint": cluster._transport._preferred + 1,
                           "status_elapsed_s": elapsed})
            uri = urlsplit(ENDPOINTS[target])
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection((uri.hostname, uri.port), timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError(f"m{target + 1} never reopened its TLS listener")
    emit("PYFT-005", live_idle_restarts=len(sample), status_elapsed_s=sample, exceptions=0)


def partial_pod_writes():
    app_name = TAG + "-partial"
    pod_name = "work"
    pod_path = f"/v1/apps/{app_name}/pods/{pod_name}"

    with connect() as writer, tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        pod_spec = nca.Pod(pod_name, "busybox:stable", replicas=0, command=["sleep", "120"],
                           env={"FIXTURE_MARKER": "original"})
        writer.apply(nca.Blueprint(apps=[nca.App(app_name, pods=[pod_spec])]))
        started = time.monotonic()
        try:
            with endpoint(cert, forward_admin) as (address, requests):
                creds = nca.Credentials.from_token(TOKEN, ca=str(cert[0]))
                with nca.Cluster.connect(address, creds) as reader:
                    def current():
                        return writer.apps.get(app_name).pods.get(pod_name)

                    def stale():
                        return reader.apps.get(app_name).pods.get(pod_name)

                    for index in range(10):
                        held = stale()
                        marker = f"resize-{index}"
                        current().update(env={"FIXTURE_MARKER": marker})
                        before = len(requests)
                        held.scale(3)
                        obtained = current().spec
                        assert obtained.env == {"FIXTURE_MARKER": marker}, obtained.env
                        assert obtained.replicas == 3, obtained.replicas
                        (request,) = requests[before:]
                        assert (request.method, request.path, request.json()) == (
                            "POST", pod_path + ":scale", {"replicas": 3})

                    for index in range(10):
                        held = stale()
                        marker = f"update-{index}"
                        current().update(env={"FIXTURE_MARKER": marker})
                        before = len(requests)
                        try:
                            held.update(image="busybox:latest")
                        except nca.ConflictError:
                            pass
                        else:
                            raise AssertionError("the stale partial update unexpectedly committed")
                        (request,) = requests[before:]
                        assert request.method == "PUT" and request.path == pod_path
                        assert request.headers["If-Match"] == str(held.version)
                        assert current().spec.env == {"FIXTURE_MARKER": marker}
                    emit("PYCOR-018", scale_cases=10, stale_partial_conflicts=10,
                         each_write_requests=1, elapsed_s=time.monotonic()-started)
        finally:
            writer.apps.delete(app_name)


def stale_blueprint_writes():
    app_name = TAG + "-cas"
    prefix = os.environ["NCA_REVIEW_PREFIX"]

    def blueprint(marker):
        return nca.Blueprint(apps=[nca.App(app_name, env={"FIXTURE_MARKER": marker})])

    with connect() as writer, tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        writer.apply(blueprint("original"))
        started = time.monotonic()
        by_writer = Counter()
        try:
            with endpoint(cert, forward_admin) as (address, requests):
                creds = nca.Credentials.from_token(TOKEN, ca=str(cert[0]))
                with nca.Cluster.connect(address, creds) as reader:
                    for index in range(20):
                        stale = reader.status().revision
                        marker = f"winner-{index}"
                        intended = blueprint(marker)
                        if index < 10:
                            writer.apply(intended)
                            writer_kind = "SDK"
                        else:
                            subprocess.run(
                                ["docker", "exec", "-i", prefix + "-m1", "nca", "--json",
                                 "blueprint", "apply", "/dev/stdin"],
                                input=json.dumps(intended.to_dict()), timeout=20, text=True,
                                capture_output=True, check=True,
                            )
                            writer_kind = "CLI"
                        winner = writer.status().revision
                        assert winner > stale
                        history = [entry.revision for entry in writer.blueprint.history()]
                        snapshot = writer.blueprint.get()
                        calls = [("apply", lambda: reader.apply(blueprint("stale"), expected_revision=stale))]
                        if index % 2 == 0:
                            calls.append(("rollback", lambda: reader.blueprint.rollback(stale, expected_revision=stale)))
                        for operation, call in calls:
                            before = len(requests)
                            try:
                                call()
                            except nca.ConflictError as caught:
                                assert caught.request_id
                            else:
                                raise AssertionError(f"stale {operation} unexpectedly committed")
                            (request,) = requests[before:]
                            assert request.headers["If-Match"] == str(stale)
                            assert writer.status().revision == winner
                            assert [entry.revision for entry in writer.blueprint.history()] == history
                            assert writer.blueprint.get() == snapshot
                            by_writer[(writer_kind, operation)] += 1
                    emit("PYEDGE-005", cases={f"{kind}_{action}": count for (kind, action), count in by_writer.items()},
                         each_conflict_requests=1, unchanged_export_and_history=True,
                         elapsed_s=time.monotonic()-started)
        finally:
            writer.apps.delete(app_name)


def watch_live_sequence():
    app_name = TAG + "-watch"
    extras = []

    def comparable(event):
        return event.cursor, event.id, event.type, event.data

    def blueprint(marker):
        pod = nca.Pod("work", "busybox:stable", command=["sleep", "120"],
                      resources=nca.Resources(cpu=0.1, memory="24Mi"),
                      placement=nca.Placement(cells=["review-outside"]))
        return nca.Blueprint(apps=[nca.App(app_name, pods=[pod], env={"FIXTURE_MARKER": marker})])

    with connect() as cluster:
        begun = time.monotonic()
        cursor = list(cluster.events.list())[-1].cursor
        cluster.apply(blueprint("initial"))
        try:
            pod = cluster.apps.get(app_name).pods.get("work")
            deadline = time.monotonic() + 40
            while not any(str(entry.status).lower() == "ready" for entry in pod.instances()):
                assert time.monotonic() < deadline, "event fixture pod never became Ready"
                time.sleep(0.25)
            for _ in range(20):
                pod.scale(0)
                pod.scale(1)
            for index in range(5):
                cluster.apply(blueprint(str(index)))
            expected = list(cluster.events.list(cursor=cursor))
            while len(expected) < 200 and len(extras) < 200:
                for _ in range(10):
                    name = f"{app_name}-{len(extras):03}"
                    cluster.apps.create(nca.App(name))
                    extras.append(name)
                expected = list(cluster.events.list(cursor=cursor))
            assert len(expected) >= 200
            expected_keys = list(map(comparable, expected))
            assert all(one.cursor < two.cursor for one, two in zip(expected, expected[1:]))
            assert len({ev.id for ev in expected}) == len(expected)
            with cluster.watch(cursor=cursor) as watch:
                assert list(map(comparable, islice(watch, len(expected)))) == expected_keys
            ready_type = nca.EventType.POD_READY
            expected_ready = [event for event in expected if event.type == ready_type]
            assert expected_ready, "watch fixture had no pod.ready events"
            with cluster.watch(events=[ready_type], cursor=cursor) as watch:
                assert list(map(comparable, islice(watch, len(expected_ready)))) == list(map(comparable, expected_ready))
            current_ready = cluster.events.list(types=[ready_type], cursor=cursor)
            assert [comparable(ev) for ev in current_ready if ev.cursor <= expected[-1].cursor] == list(
                map(comparable, expected_ready))
            with cluster.watch(cursor=expected[99].cursor) as watch:
                assert list(map(comparable, islice(watch, len(expected) - 100))) == expected_keys[100:]

            async def measured_async_watch():
                ticks = []

                async def heartbeat():
                    while True:
                        ticks.append(time.monotonic())
                        await asyncio.sleep(0.01)

                ticker = asyncio.create_task(heartbeat())
                output = []
                try:
                    with cluster.watch(cursor=cursor) as watch:
                        async for event in watch:
                            output.append(comparable(event))
                            if len(output) == len(expected):
                                break
                    await asyncio.sleep(0.05)
                finally:
                    ticker.cancel()
                    try:
                        await ticker
                    except asyncio.CancelledError:
                        pass
                assert output == expected_keys
                assert len(ticks) >= 5
                return max(longer - shorter for shorter, longer in zip(ticks, ticks[1:]))

            longest_gap = asyncio.run(measured_async_watch())
            assert longest_gap <= 0.1, longest_gap
            emit("PYCOR-020", events=len(expected), scales_up=20, scales_down=20, applies=5,
                 additional_app_creates=len(extras), pod_ready_events=len(expected_ready),
                 starting_cursor=cursor, resumed_after_cursor=expected[99].cursor,
                 event_sequence_ids=[entry.id for entry in expected], maximum_async_tick_gap_s=longest_gap,
                 all_sequences_equal=True, elapsed_s=time.monotonic()-begun)
        finally:
            cluster.apps.delete(app_name)
            for name in extras:
                cluster.apps.delete(name)


def missing_resources():
    salt = TAG + "-outside"
    app = nca.App(TAG, pods=[nca.Pod("work", "busybox:stable", replicas=0, ports=[80])],
                  routes=[nca.Route("entry", "review.invalid", "work:80", https=False)],
                  volumes=[nca.Volume("durable", type="persistent", retain=False)])
    mismatches = []
    with connect() as cluster:
        cluster.apply(nca.Blueprint(apps=[app, nca.App(salt)]))
        try:
            absent = "fixture-never-created"
            original = cluster.apps.get(TAG)
            outside = cluster.apps.get(salt)
            getters = {
                "apps": cluster.apps.get, "machines": cluster.machines.get, "cells": cluster.cells.get,
                "registries": cluster.registries.get, "pod": original.pods.get, "volume": original.volumes.get,
                "cron": original.crons.get, "route": original.routes.get, "job": original.jobs.get,
                "role": cluster.roles.get, "secret": cluster.secrets.get, "webhook": cluster.webhooks.get,
                "autoscaling": cluster.autoscaling.get,
            }
            deletes = {
                "app": cluster.apps.delete, "pod": original.pods.delete, "volume": original.volumes.delete,
                "cron": original.crons.delete, "route": original.routes.delete, "connection": cluster.connections.delete,
                "registry": cluster.registries.delete, "cell": cluster.cells.delete, "secret": cluster.secrets.delete,
                "autoscaling": cluster.autoscaling.delete, "role": cluster.roles.delete, "webhook": cluster.webhooks.delete,
            }
            before = cluster.blueprint.get()

            def expect_missing(label, operation, *args):
                try:
                    operation(*args)
                except nca.NotFoundError as error:
                    if error.request_id:
                        emit("PYEDGE-009", attempt=label, error=error.code, request_id_present=True)
                        return
                except nca.ContainerAppsError as error:
                    mismatches.append({"attempt": label, "error": error.code, "class": type(error).__name__})
                    return
                mismatches.append({"attempt": label, "error": "returned or missing request ID"})

            for name, operation in getters.items():
                expect_missing(f"{name}.get never existed", operation,
                               "00000000000000ff" if name == "machines" else absent)
            for name, operation in deletes.items():
                expect_missing(f"{name}.delete never existed", operation, absent)
            assert cluster.blueprint.get() == before
            for name, getter, key in (
                ("pod", outside.pods.get, "work"), ("volume", outside.volumes.get, "durable"),
                ("route", outside.routes.get, "entry"),
            ):
                expect_missing(f"{name}.get only in other app", getter, key)
            held = [(original.routes.get("entry"), "routes"), (original.volumes.get("durable"), "volumes")]
            with connect() as writer:
                owner = writer.apps.get(TAG)
                owner.routes.delete("entry")
                owner.volumes.delete("durable")
                for handle, name in held:
                    expect_missing(f"held {name} resource deleted", handle.refresh)
            emit("PYEDGE-009", mismatches=mismatches, expected_refusals=len(getters) + len(deletes) + 5,
                 blueprint_unchanged_after_missing_deletions=True)
            assert not mismatches, mismatches
        finally:
            cluster.apps.delete(TAG)
            cluster.apps.delete(salt)


def main():
    cases = {"paging": paging, "paging-boundaries": paging_boundaries,
             "eager-negative-control": eager_negative_control, "jobs": jobs,
             "cron-history": cron_history, "root-imports": root_imports,
             "profiles": profiles, "job-id-wire": job_handle_case, "blueprint-wire": blueprint_wire,
             "blueprint-live": blueprint_live, "idle-restarts": idle_restarts,
             "partial-pod-writes": partial_pod_writes,
             "stale-blueprint-writes": stale_blueprint_writes,
             "watch-live-sequence": watch_live_sequence,
             "missing-resources": missing_resources}
    cases[sys.argv[2]]()


if __name__ == "__main__":
    main()

