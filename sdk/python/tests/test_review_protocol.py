"""Code-review witnesses through normal SDK entry points, over real HTTPS."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import is_dataclass
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import pickle
import random
import select
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import nabedra_container_apps as nca

from review_reference import check_reference, reference_owners
from review_wire import Reply, answer, certificates, emit, endpoint, error, unicode_bytes, unicode_corpus


STATUS = {"id": "cluster-1", "name": "review", "revision": 12, "voters": ["m1"]}
BOOTSTRAP_ROUTES = {"/v1/status", "/v1/machines"}


def machines(versions):
    return {"items": [{"id": f"m{i}", "daemon_version": v} for i, v in enumerate(versions, 1)]}


def bootstrap(request):
    path = urlsplit(request.path).path
    if path == "/v1/status":
        return answer(STATUS)
    if path == "/v1/machines":
        return answer(machines(["1.0.0"]))
    raise AssertionError(f"unexpected route {path}")


class ProtocolReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.cert = certificates(directory.name)
        cls.credentials = nca.Credentials.from_token("synthetic-fixture-token", ca=str(cls.cert[0]))

    def test_PYCOR_012_reference_signatures_and_registry_removal_control(self):
        cluster, owners = reference_owners()
        with cluster:
            differences = []
            total = 0
            for name, reference, observed, optional in check_reference(owners):
                total += 1
                if reference != observed:
                    differences.append((name, reference, observed))
                emit("PYCOR-012", reference_check=name, expected=reference, observed=observed, optional=optional)
            self.assertGreaterEqual(total, 100)
            self.assertFalse(hasattr(cluster.machines, "create"))
            self.assertEqual(differences, [])
            with patch.object(type(cluster.registries), "test", None):
                missing = [(name, reference) for name, reference, observed, _ in check_reference(owners)
                           if observed is None]
            self.assertEqual(missing, [("cluster.registries.test", ["name"])])
            emit("PYCOR-012", manifest_methods=total, documented_parameter_mismatches=len(differences),
                 removed_registry_test_detected=True)

    def test_PYCOR_012_connection_id_keyword_keeps_the_legacy_name_alias(self):
        def script(request):
            return Reply() if request.method == "DELETE" else bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                cluster.connections.delete("frontend->backend")
                cluster.connections.delete(id="frontend->backend")
                cluster.connections.delete(name="frontend->backend")
                with self.assertRaises(TypeError):
                    cluster.connections.delete()
                with self.assertRaises(TypeError):
                    cluster.connections.delete(id="a", name="b")
        self.assertEqual([(req.method, req.path) for req in requests if req.method == "DELETE"],
                         [("DELETE", "/v1/connections/frontend-%3Ebackend")] * 3)

    def test_job_run_list_pages_lazily_and_keeps_retained_run_ids(self):
        path = "/v1/apps/studio/job-runs"

        def script(request):
            route = urlsplit(request.path)
            if route.path == "/v1/apps/studio":
                return answer({"name": "studio", "spec": {"name": "studio"}})
            if route.path == path:
                token = parse_qs(route.query).get("page_token")
                if token == ["p2"]:
                    return answer({"items": [{"id": "run-b", "job": "current",
                                              "attempt": 1, "state": "running"}]})
                return answer({"items": [{"id": "run-a", "job": "deleted",
                                          "attempt": 2, "state": "succeeded"}],
                               "next_page_token": "p2"})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                runs = cluster.apps.get("studio").jobs.list()
                self.assertFalse(any(urlsplit(req.path).path == path for req in requests))
                self.assertEqual((runs[0].id, runs[0].job, runs[0].raw["attempt"]),
                                 ("run-a", "deleted", 2))
                self.assertEqual(sum(urlsplit(req.path).path == path for req in requests), 1)
                self.assertEqual([run.id for run in runs], ["run-a", "run-b"])
                self.assertEqual([run.id for run in runs], ["run-a", "run-b"])
        self.assertEqual(sum(urlsplit(req.path).path == path for req in requests), 2)

    def test_job_run_list_requires_collection_without_reclassifying_other_errors(self):
        path = "/v1/apps/studio/job-runs"
        cases = [
            (404, "not_found", 'no resource collection "job-runs"', nca.UnavailableError),
            (404, "not_found", 'app "studio" not found', nca.NotFoundError),
            (403, "forbidden", "the custom role cannot use this operation", nca.ForbiddenError),
        ]
        for status, code, message, error_type in cases:
            with self.subTest(message=message):
                def script(request):
                    route = urlsplit(request.path).path
                    if route == "/v1/apps/studio":
                        return answer({"name": "studio", "spec": {"name": "studio"}})
                    if route == "/v1/apps/studio/jobs/run-a":
                        return answer({"id": "run-a", "job": "deleted", "attempt": 2, "state": "succeeded"})
                    if route == path:
                        return answer({"error": {"code": code, "message": message,
                                                 "request_id": "job-runs-request"}}, status)
                    return bootstrap(request)

                with endpoint(self.cert, script) as (address, requests):
                    # The bootstrap advertises the same daemon version in every case.
                    with nca.Cluster.connect(address, self.credentials) as cluster:
                        jobs = cluster.apps.get("studio").jobs
                        with self.assertRaises(error_type) as caught:
                            jobs.list().all()
                        self.assertEqual(caught.exception.request_id, "job-runs-request")
                        self.assertEqual(caught.exception.status, status)
                        if error_type is nca.UnavailableError:
                            self.assertIn("requires a daemon", caught.exception.message)
                        else:
                            self.assertEqual(caught.exception.message, message)
                        known = jobs.get("run-a")
                        self.assertEqual((known.id, known.status().state), ("run-a", "succeeded"))
                self.assertNotIn("/v1/apps/studio/jobs", [urlsplit(req.path).path for req in requests])

    def test_PYCMP_001_all_daemon_versions_before_return(self):
        cases = [
            (["1.0.0"] * 3, None),
            (["1.0.0", "1.0.7", "1.4.0"], None),
            (["1.0.0", "0.9.0", "1.0.0"], (2, "0.9.0")),
            (["1.0.0", "1.0.0", "2.0.0"], (3, "2.0.0")),
            (["2.0.0"] * 3, (1, "2.0.0")),
            (["1.0.0", "3.1.0", "3.1.0"], (2, "3.1.0")),
        ]
        for versions, mismatch in cases:
            with self.subTest(versions=versions):
                def script(request):
                    if urlsplit(request.path).path == "/v1/machines":
                        return answer(machines(versions))
                    return bootstrap(request)

                with endpoint(self.cert, script) as (address, requests):
                    try:
                        if mismatch:
                            with self.assertRaises(nca.ContainerAppsError) as caught:
                                nca.Cluster.connect(address, self.credentials).disconnect()
                            self.assertIs(type(caught.exception), nca.ContainerAppsError)
                            for part in ("1.0.0", f"m{mismatch[0]}", mismatch[1]):
                                self.assertIn(part, str(caught.exception))
                        else:
                            with nca.Cluster.connect(address, self.credentials) as cluster:
                                self.assertEqual(cluster.endpoints, [address])
                        self.assertEqual([urlsplit(r.path).path for r in requests], ["/v1/status", "/v1/machines"])
                    finally:
                        emit("PYCMP-001", versions=versions, routes=[r.path for r in requests])

    def test_PYCMP_002_exact_errors_on_ten_routes(self):
        error_codes = {
            "unauthenticated": (401, nca.AuthenticationError),
            "forbidden": (403, nca.ForbiddenError),
            "not_found": (404, nca.NotFoundError),
            "conflict": (409, nca.ConflictError),
            "invalid": (400, nca.ValidationError),
            "unavailable": (503, nca.UnavailableError),
            "unknown_outcome": (504, nca.UnknownOutcomeError),
        }
        calls = {
            "/v1/status": lambda c: c.status(),
            "/v1/resources": lambda c: c.resources(),
            "/v1/metrics": lambda c: c.metrics(),
            "/v1/blueprint": lambda c: c.blueprint.get(),
            "/v1/apps/missing": lambda c: c.apps.get("missing"),
            "/v1/apps": lambda c: list(c.apps.list()),
            "/v1/blueprint/history": lambda c: list(c.blueprint.history()),
            "/v1/secrets": lambda c: list(c.secrets.list()),
            "/v1/tokens": lambda c: list(c.tokens.list()),
            "/v1/events": lambda c: next(c.watch()),
        }
        reply = None

        def script(request):
            return reply if reply is not None else bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                for (route, call), (code, (status, cls)) in product(calls.items(), error_codes.items()):
                    with self.subTest(route=route, code=code):
                        reply = error(status, code)
                        before = len(requests)
                        with self.assertRaises(cls) as caught:
                            call(cluster)
                        exc = caught.exception
                        self.assertIs(type(exc), cls)
                        self.assertEqual((exc.status, exc.code, exc.message, exc.request_id),
                                         (status, code, f"scripted {code}", "fixture-request"))
                        self.assertEqual([urlsplit(r.path).path for r in requests[before:]], [route])
                        emit("PYCMP-002", route=route, code=code, status=status, exception=cls.__name__)
                for malformed in (error(502, "future"), Reply(502, b"bad gateway"), Reply(404, b"not JSON")):
                    reply = malformed
                    with self.subTest(malformed=malformed), self.assertRaises(nca.ContainerAppsError) as caught:
                        cluster.status()
                    self.assertIs(type(caught.exception), nca.ContainerAppsError)
                    self.assertEqual(caught.exception.status, malformed.status)

    def test_PYCMP_002_unavailable_has_exact_class(self):
        reject = False

        def script(request):
            return error(503, "unavailable") if reject else bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                reject = True
                before = len(requests)
                with self.assertRaises(nca.ContainerAppsError) as caught:
                    cluster.status()
                self.assertIs(type(caught.exception), nca.UnavailableError)
                self.assertEqual(len(requests) - before, 1)

    def test_PYCMP_003_hierarchy_and_invalid_response_type(self):
        names = ("AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError",
                 "ValidationError", "UnavailableError", "UnknownOutcomeError", "TransportError")
        for name in names:
            cls = getattr(nca, name)
            self.assertEqual(cls.__mro__, (cls, nca.ContainerAppsError, Exception, BaseException, object))
        bad = False

        def script(request):
            if bad:
                return answer({**STATUS, "revision": "unknown"})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, _):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                bad = True
                with self.assertRaises(nca.TransportError):
                    cluster.status()

    def test_PYCMP_003_tls_errors_never_escape_connect(self):
        wrong_ca = nca.Credentials.from_token("synthetic-fixture-token")
        with endpoint(self.cert, bootstrap) as (address, requests):
            try:
                with self.assertRaises(nca.TransportError):
                    nca.Cluster.connect(address, wrong_ca)
            except ssl.SSLError:
                self.fail("a raw TLS exception escaped Cluster.connect")
            self.assertFalse(requests)
            emit("PYCMP-003", fault="untrusted fixture certificate", class_name="TransportError",
                 received_http_requests=0)

    def test_PYCOR_016_denied_write_does_not_reuse_the_connection(self):
        def script(request):
            if request.method == "PUT":
                return error(403, "forbidden")
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                with self.assertRaises(nca.ForbiddenError):
                    cluster.apply(nca.Blueprint())
                self.assertEqual(cluster.status().id, STATUS["id"])
                refused, read = requests[before:]
                self.assertEqual((refused.method, read.method), ("PUT", "GET"))
                self.assertNotEqual(refused.peer_port, read.peer_port)
                emit("PYCOR-016", case="read after a denied write", requests=2, new_connection=True)

    def test_PYCOR_009_PYCOR_010_plan_and_apply_wire(self):
        document = nca.Blueprint(apps=[nca.App("review", pods=[nca.Pod("web", "busybox:stable", replicas=0)])])
        planned = {"changes": [{"action": "create", "kind": "app", "name": "review"}]}

        def script(request):
            if request.path == "/v1/blueprint/plan":
                return answer(planned)
            if request.path == "/v1/blueprint":
                return answer({"revision": 19})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                self.assertEqual(cluster.plan(document).changes[0].name, "review")
                self.assertEqual(cluster.apply(document, expected_revision=12).revision, 19)
                self.assertEqual([(r.method, r.path, r.json()) for r in requests[before:]],
                                 [("POST", "/v1/blueprint/plan", document.to_dict()),
                                  ("PUT", "/v1/blueprint", document.to_dict())])
                self.assertEqual(requests[-1].headers.get("If-Match"), "12")
                emit("PYCOR-009", method=requests[-2].method, path=requests[-2].path)
                emit("PYCOR-010", method=requests[-1].method, path=requests[-1].path, revision=19)

    def test_PYEDGE_008_empty_intermediate_page_and_repeated_token(self):
        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                def script(request):
                    parts = urlsplit(request.path)
                    if parts.path != "/v1/secrets":
                        return bootstrap(request)
                    if "page_token" not in parse_qs(parts.query):
                        return answer({"items": [], "next_page_token": "next"})
                    if repeat:
                        return answer({"items": [], "next_page_token": "next"})
                    return answer({"items": [{"name": "a"}, {"name": "b"}, {"name": "c"}]})

                with endpoint(self.cert, script) as (address, requests):
                    with nca.Cluster.connect(address, self.credentials) as cluster:
                        before = len(requests)
                        lazy = cluster.secrets.list()
                        self.assertEqual(len(requests), before)
                        try:
                            if repeat:
                                with self.assertRaises(nca.TransportError):
                                    list(lazy)
                            else:
                                self.assertEqual([secret.name for secret in lazy], ["a", "b", "c"])
                        finally:
                            emit("PYEDGE-008", repeated_token=repeat,
                                 routes=[r.path for r in requests[before:]])
                        self.assertEqual(len(requests) - before, 2)

    def test_PYEDGE_007_unicode_and_full_value_on_sdk_wire(self):
        samples = unicode_corpus()
        env = {**samples, "WIRE_LIMIT": unicode_bytes(131_072)}
        pod = nca.Pod("web", "busybox:stable", env=env, command=list(samples.values()),
                      args=list(samples.values()), replicas=0,
                      placement=nca.Placement(selector=nca.MachineSelector(labels=samples)))
        bp = nca.Blueprint(apps=[nca.App("review", pods=[pod])])

        def script(request):
            return answer({"revision": 19}) if request.path == "/v1/blueprint" else bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                self.assertEqual(cluster.apply(bp).revision, 19)
                try:
                    wire = requests[-1].json()["apps"][0]["pods"][0]
                except UnicodeDecodeError:
                    self.fail("the wire payload is not UTF-8 JSON")
                for actual, expected in ((wire["env"], env), (wire["command"], pod.command),
                                         (wire["args"], pod.args),
                                         (wire["placement"]["selector"]["labels"], samples)):
                    self.assertTrue(actual == expected)
                self.assertEqual(len(wire["env"]["WIRE_LIMIT"].encode("utf-8")), 131_072)
                for value in ("bad\0value", unicode_bytes(131_073)):
                    pod.env["WIRE_LIMIT"] = value
                    with self.assertRaises(nca.ValidationError):
                        cluster.apply(bp)
                self.assertEqual(len(requests) - before, 1)
                emit("PYEDGE-007", samples=len(samples), exact_wire_value_bytes=131_072,
                     local_rejections=2, positive_requests=1)

    def test_PYEDGE_004_invalid_specs_rejected_before_public_sends(self):
        names = ["a/b", "..", "a%b", "a b", "Alpha", "1a", "a" * 64, "a-", "", "a\n"]
        durations = ["10x", "-5s", "", "3 sec", "h", "2hour", "NaN", "s", "2m3s", "1.5s"]
        sizes = ["8GB", "-1Gi", "Gi", "-1", "", "4kB", "12 XB", "Mi", "3m", "Inf"]
        cpus = ["2", True, False, -1, -0.5, float("nan"), float("inf"), float("-inf"), [], {}]
        replicas = [-1, -2, True, False, 1.5, "1", None, [], {}, 2**32]
        placements = [
            {"isolation": "Shared"}, {"isolation": "private"}, {"isolation": ""},
            {"isolation": ["app"]}, {"isolation": 3},
            {"strategy": "spread-all"}, {"strategy": "Spread"}, {"strategy": ""},
            {"strategy": ["pack"]}, {"strategy": -1},
        ]

        def malformed_field(spec, key, value, field):
            # Mutable dataclasses can acquire invalid state after valid construction.
            setattr(spec, key, value)
            return nca.Pod("web", "busybox:stable", **{field: spec})

        malformed = (
            [nca.Pod(name, "busybox:stable") for name in names]
            + [malformed_field(nca.Lifecycle(), "drain_timeout", duration, "lifecycle")
               for duration in durations]
            + [malformed_field(nca.Resources(), "memory", size, "resources") for size in sizes]
            + [malformed_field(nca.Resources(), "cpu", cpu, "resources") for cpu in cpus]
            + [nca.Pod("web", "busybox:stable", replicas=count) for count in replicas]
            + [nca.Pod("web", "busybox:stable", placement=nca.Placement(**fields)) for fields in placements]
        )

        def script(request):
            if request.path == "/v1/apps/app":
                return answer({"name": "app"})
            if request.path == "/v1/apps/app/pods/web":
                return answer({"spec": {"name": "web", "image": "busybox:stable"}, "version": 19})
            if request.path == "/v1/blueprint":
                return answer({"revision": 20})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                collection = cluster.apps.get("app").pods
                pod = collection.get("web")
                before = len(requests)
                for index, value in enumerate(malformed):
                    blueprint = nca.Blueprint(apps=[nca.App("app", pods=[value])])
                    for send in (blueprint.validate, lambda: cluster.apply(blueprint), lambda: cluster.plan(blueprint),
                                 lambda: collection.create(value), lambda: collection.update("web", value)):
                        with self.subTest(case=index, entry=send.__name__):
                            with self.assertRaises(nca.ValidationError):
                                send()
                for count in replicas:
                    with self.assertRaises(nca.ValidationError):
                        pod.scale(count)
                for duration in durations:
                    with self.assertRaises(nca.ValidationError):
                        cluster.tokens.create("read", expires_in=duration)
                self.assertEqual(len(requests), before)
                longest = nca.Pod("a" * 63, "busybox:stable", replicas=0)
                self.assertEqual(cluster.apply(nca.Blueprint(apps=[nca.App("app", pods=[longest])])).revision, 20)
                emit("PYEDGE-004", invalid_values=len(malformed), blueprint_validation=60,
                     four_send_paths=240, scale_rejections=10, token_rejections=10,
                     invalid_requests=0, maximum_name_bytes=63)

    def test_PYEDGE_012_unknown_events_round_trip_sync_async_list(self):
        unknown = ("machine.hibernated", "x.y", "x" * 200, "優先.électrique", "empty.data")
        events = []
        for index in range(1, 101):
            slot = index // 5
            kind = unknown[(slot - 1) % len(unknown)] if index % 5 == 0 else "pod.ready"
            events.append({"seq": index, "type": kind, "data": {} if kind == "empty.data" else {"index": index}})
        wants = [(event["seq"], event["type"].encode(), event["data"]) for event in events]

        def contents(records):
            return b"\n".join(json.dumps(obj, ensure_ascii=False).encode() + b"\n" for obj in records)

        def script(request):
            parts = urlsplit(request.path)
            if parts.path != "/v1/events":
                return bootstrap(request)
            args = parse_qs(parts.query)
            cursor = int(args["cursor"][0])
            if "follow" not in args:
                return answer({"items": events})
            if cursor >= len(events):
                return error(404, "not_found")
            end = 50 if cursor == 0 else 100
            body = contents(events[cursor:end])
            return Reply(body=body, content_length=len(body) + 10 if cursor == 0 else None, close=True)

        async def async_watch(cluster):
            with cluster.watch(cursor=0) as watch:
                seen = [await anext(watch) for _ in range(100)]
                return seen, watch.cursor

        def event_values(stream):
            return [(entry.id, entry.type.encode(), entry.data) for entry in stream]

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                try:
                    with cluster.watch(cursor=0) as watch:
                        sync = [next(watch) for _ in range(100)]
                        self.assertEqual(watch.cursor, 100)
                    asynchronous, cursor = asyncio.run(async_watch(cluster))
                except nca.ContainerAppsError:
                    self.fail("watch stopped before delivering all 100 events")
                self.assertEqual(cursor, 100)
                for stream in (sync, asynchronous, cluster.events.list(cursor=0)):
                    self.assertEqual(event_values(stream), wants)
                opened = [parse_qs(urlsplit(r.path).query)["cursor"][0] for r in requests[before:]]
                self.assertEqual(opened, ["0", "50", "0", "50", "0"])
                emit("PYEDGE-012", events=100, unknown=20, sync=100, asynchronous=100, listed=100,
                     final_cursor=cursor, request_cursors=opened)

    def test_PYFT_004_nonretryable_status_and_single_success(self):
        codes = [("unauthenticated", 401), ("forbidden", 403), ("not_found", 404),
                 ("conflict", 409), ("invalid", 400), (None, 200)]
        calls = [
            lambda c: c.apply(nca.Blueprint()), lambda c: c.blueprint.rollback(1),
            lambda c: c.secrets.set("token-ref", "synthetic"), lambda c: c.tokens.create("read"),
            lambda c: c.secrets.delete("token-ref"), lambda c: c.connections.delete("a->b"),
        ]
        current = None

        def script(request):
            if request.method == "GET":
                return bootstrap(request)
            if current is None:
                return answer({"revision": 14, "id": "fake-token"})
            return error(current[1], current[0])

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                for (code, status), call in product(codes, calls):
                    current = (code, status) if code else None
                    before = len(requests)
                    with self.subTest(code=code, call=calls.index(call)):
                        if code:
                            with self.assertRaises(nca.ContainerAppsError) as caught:
                                call(cluster)
                            self.assertEqual(caught.exception.code, code)
                        else:
                            call(cluster)
                        self.assertEqual(len(requests) - before, 1)
                        emit("PYFT-004", code=code, method=requests[-1].method, path=requests[-1].path, count=1)

    def test_PYFT_002_drip_body_has_an_absolute_deadline(self):
        slow = False
        deadline = 0.25
        delay = 0.06
        body = b'{"revision":34,"state":"pending","data":"' + b"x" * 24 + b'"}'

        def drip(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            for byte in body:
                handler.wfile.write(bytes([byte]))
                handler.wfile.flush()
                time.sleep(delay)

        def script(request):
            if request.path == "/v1/apps/app":
                return answer({"name": "app"})
            if slow:
                return drip
            return bootstrap(request)

        for count in (1, 3):
            with ExitStack() as stack:
                servers = [stack.enter_context(endpoint(self.cert, script)) for _ in range(count)]
                addresses = [address for address, _ in servers]
                cluster = stack.enter_context(nca.Cluster.connect(addresses, self.credentials, deadline))
                app = cluster.apps.get("app")
                cases = (
                    ("status", cluster.status, nca.TransportError),
                    ("apps.list", lambda: list(cluster.apps.list()), nca.TransportError),
                    ("apply", lambda: cluster.apply(nca.Blueprint()), nca.UnknownOutcomeError),
                    ("jobs.create", lambda: app.jobs.create(nca.Job("test", "busybox:stable")),
                     nca.UnknownOutcomeError),
                )
                slow = True
                try:
                    for name, call, exc in cases:
                        with self.subTest(endpoints=count, method=name):
                            start = time.monotonic()
                            with self.assertRaises(exc):
                                call()
                            elapsed = time.monotonic() - start
                            bound = count * deadline + 0.5
                            self.assertLess(elapsed, bound)
                            emit("PYFT-002", method=name, endpoints=count, endpoint_budget_s=deadline,
                                 byte_delay_s=delay, elapsed_s=elapsed, max_s=bound, exception=exc.__name__)
                finally:
                    slow = False

    def test_PYFT_002_stalled_resolution_obeys_endpoint_deadline(self):
        release = threading.Event()
        attempted = threading.Event()
        original = socket.getaddrinfo

        def resolver(host, port, *args, **kwargs):
            if host == "sdk-review-stalled.invalid" and not kwargs.get("flags"):
                attempted.set()
                release.wait(5)
                raise socket.gaierror(socket.EAI_NONAME, "synthetic stalled resolver")
            return original(host, port, *args, **kwargs)

        try:
            with patch.object(socket, "getaddrinfo", resolver):
                start = time.monotonic()
                with self.assertRaises(nca.TransportError):
                    nca.Cluster.connect("sdk-review-stalled.invalid:7400", self.credentials, "0.25")
                elapsed = time.monotonic() - start
                self.assertTrue(attempted.is_set())
                self.assertGreaterEqual(elapsed, 0.25)
                self.assertLess(elapsed, 1)
                emit("PYFT-002", fault="stalled DNS", endpoint_budget_s=0.25, elapsed_s=elapsed)
        finally:
            release.set()

    def test_PYCOR_004_shared_lazy_list_is_fetched_once(self):
        def script(request):
            parts = urlsplit(request.path)
            if parts.path != "/v1/secrets":
                return bootstrap(request)
            cursor = int(parse_qs(parts.query).get("page_token", ["0"])[0])
            end = min(cursor + 100, 250)
            time.sleep(0.01)
            return answer({"items": [{"name": f"secret-{i:03d}"} for i in range(cursor, end)],
                           "next_page_token": str(end) if end < 250 else None})

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster, ThreadPoolExecutor(16) as pool:
                listing = cluster.secrets.list()
                before = len(requests)
                expected = [f"secret-{i:03d}" for i in range(250)]
                outputs = list(pool.map(lambda _: [entry.name for entry in listing], range(16)))
                self.assertEqual(outputs, [expected] * 16)
                self.assertEqual(len(requests) - before, 3)
                emit("PYCOR-004", threads=16, entries_per_thread=250, requests=len(requests) - before)

    def test_PYFT_011_classification_across_27_endpoint_outcomes(self):
        for pattern in product(("refuse", "unavailable", "cut"), repeat=3):
            for write in (False, True):
                with self.subTest(pattern=pattern, write=write), ExitStack() as stack:
                    serving_bootstrap = True
                    addresses = []
                    logs = []
                    for mode in pattern:
                        if mode == "refuse":
                            # Bound but not listening, so no unrelated process can claim this port.
                            reserved = stack.enter_context(socket.socket())
                            reserved.bind(("127.0.0.1", 0))
                            addresses.append(f"127.0.0.1:{reserved.getsockname()[1]}")
                            continue

                        def script(request, mode=mode):
                            if serving_bootstrap:
                                return bootstrap(request)
                            return error(503, "unavailable") if mode == "unavailable" else None

                        address, events = stack.enter_context(endpoint(self.cert, script))
                        addresses.append(address)
                        logs.append(events)
                    if all(mode == "refuse" for mode in pattern):
                        with self.assertRaises(nca.TransportError):
                            nca.Cluster.connect(addresses, self.credentials, timeout=1)
                        # Bootstrap a handle while the listeners are up, then stop
                        # them before exercising the call on that same handle.
                        with ExitStack() as listeners:
                            def initial_reply(request):
                                reply = bootstrap(request)
                                return Reply(status=reply.status, body=reply.body, close=True)

                            active = [listeners.enter_context(endpoint(self.cert, initial_reply))
                                      for _ in pattern]
                            cluster = nca.Cluster.connect([address for address, _ in active],
                                                          self.credentials, timeout=1)
                        with cluster:
                            starts = [len(log) for _, log in active]
                            with self.assertRaises(nca.TransportError) as caught:
                                cluster.apply(nca.Blueprint()) if write else cluster.status()
                            self.assertIs(type(caught.exception), nca.TransportError)
                            self.assertEqual(starts, [len(log) for _, log in active])
                        emit("PYFT-011", pattern=pattern, write=write, outcome="TransportError",
                             phase="connected_call", received=0)
                        continue
                    with nca.Cluster.connect(addresses, self.credentials, timeout=1) as cluster:
                        starts = [len(log) for log in logs]
                        serving_bootstrap = False
                        expected = (nca.UnknownOutcomeError if write and "cut" in pattern
                                    else nca.UnavailableError if "unavailable" in pattern
                                    else nca.TransportError)
                        with self.assertRaises(expected) as caught:
                            cluster.apply(nca.Blueprint()) if write else cluster.status()
                        self.assertIs(type(caught.exception), expected)
                        observed = [request for log, start in zip(logs, starts) for request in log[start:]]
                        self.assertEqual(len(observed), len(logs))
                        if write:
                            self.assertEqual(len({r.headers["Idempotency-Key"] for r in observed}), 1)
                        emit("PYFT-011", pattern=pattern, write=write, outcome=expected.__name__,
                             received=len(observed))

    def test_PYFT_006_partial_response_and_PYFT_008_follow_completion(self):
        route = "/v1/apps/app/pods/web/instances"
        cut = False

        def script(request):
            path = urlsplit(request.path).path
            if path == route:
                return answer([{"name": "web-0", "id": "app/web/0"}])
            if path == route + "/0/logs":
                return Reply(body=b'{"line":"first"}\n', content_length=50 if cut else None, close=True)
            if cut:
                return Reply(body=b'{"revision":34}', content_length=30, close=True)
            if path == "/v1/apps/app":
                return answer({"name": "app"})
            if path == "/v1/apps/app/pods/web":
                return answer({"name": "web", "image": "busybox:stable"})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, _):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                self.assertEqual(list(instance.logs(follow=True)), ["first"])
                cut = True
                with self.assertRaises(nca.TransportError):
                    cluster.status()
                with self.assertRaises(nca.UnknownOutcomeError):
                    cluster.apply(nca.Blueprint())
                lines = instance.logs(follow=True)
                self.assertEqual(next(lines), "first")
                with self.assertRaises(nca.TransportError):
                    next(lines)
                emit("PYFT-006", cut="before Content-Length", status="TransportError",
                     apply="UnknownOutcomeError", logs="TransportError")
                emit("PYFT-008", clean_lines=1, cut_delivered_lines=1, cut_error="TransportError")

    def test_PYFT_008_chunked_follow_requires_terminating_chunk(self):
        path = "/v1/apps/app/pods/web/instances"
        clean = True

        def chunked(handler):
            line = b'{"line":"first"}\n'
            handler.send_response(200)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(f"{len(line):x}\r\n".encode("ascii") + line + b"\r\n")
            if clean:
                handler.wfile.write(b"0\r\nReview-Trailer: yes\r\n\r\n")
            handler.close_connection = True

        def script(request):
            route = urlsplit(request.path).path
            if route == path:
                return answer([{"name": "web-0", "id": "app/web/0"}])
            if route == path + "/0/logs":
                return chunked
            if route == "/v1/apps/app":
                return answer({"name": "app"})
            if route == "/v1/apps/app/pods/web":
                return answer({"name": "web", "image": "busybox:stable"})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, _):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                self.assertEqual(list(instance.logs(follow=True)), ["first"])
                clean = False
                lines = instance.logs(follow=True)
                self.assertEqual(next(lines), "first")
                with self.assertRaises(nca.TransportError):
                    next(lines)
                emit("PYFT-008", transfer_encoding="chunked", clean_trailers=True,
                     cut_delivered_lines=1, cut_error="TransportError")

    def test_PYSEC_003_redirects_are_errors_for_calls_and_streams(self):
        code = None
        route = "/v1/apps/app/pods/web/instances"

        def script(request):
            path = urlsplit(request.path).path
            if code is not None:
                def redirect(handler):
                    handler.send_response(code)
                    handler.send_header("Location", f"https://127.0.0.2:{other.getsockname()[1]}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                return redirect
            if path == "/v1/apps/app":
                return answer({"name": "app"})
            if path == "/v1/apps/app/pods/web":
                return answer({"name": "web", "image": "busybox:stable"})
            if path == route:
                return answer([{"name": "web-0", "id": "app/web/0"}])
            return bootstrap(request)

        with socket.socket() as other, endpoint(self.cert, script) as (address, served):
            other.bind(("127.0.0.2", 0))
            other.listen()
            with nca.Cluster.connect(address, self.credentials) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                calls = (cluster.status, lambda: cluster.apply(nca.Blueprint()),
                         lambda: next(instance.logs()), lambda: next(cluster.watch()))
                for code, call in product((301, 302, 303, 307, 308), calls):
                    with self.subTest(code=code, call=calls.index(call)):
                        with self.assertRaises(nca.ContainerAppsError) as caught:
                            call()
                        self.assertEqual(caught.exception.status, code)
                        self.assertIn(str(code), str(caught.exception))
                        self.assertFalse(select.select([other], [], [], 0)[0])
                        emit("PYSEC-003", status=code, path=served[-1].path, second_listener_calls=0)

    def test_PYSEC_004_echoed_auth_and_token_str(self):
        def script(request):
            if request.path == "/v1/tokens":
                return answer({"id": "token-id", "token": "synthetic-created-token"})
            if request.path == "/v1/metrics":
                token = self.credentials.token
                return answer({"error": {"code": "invalid", "message": f"Bearer {token}",
                                         "request_id": token}}, 400)
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, _):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                token = cluster.tokens.create("read")
                self.assertEqual(token.token, "synthetic-created-token")
                self.assertNotIn(token.token, str(token))
                self.assertNotIn(token.token, repr(token))
                with self.assertRaises(nca.ValidationError) as caught:
                    cluster.metrics()
                self.assertNotIn(self.credentials.token, str(caught.exception))
                self.assertNotIn(self.credentials.token, repr(caught.exception))
                emit("PYSEC-004", synthetic_token_visible_in_str=False, echoed_tokens_visible=False)

    def test_PYSEC_007_registry_requires_a_secret_before_writing(self):
        with tempfile.TemporaryDirectory() as path, endpoint(self.cert, bootstrap) as (address, requests):
            target = Path(path) / "blueprint.json"
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                for password in ("synthetic-password", b"fixture", 123, None):
                    credentials = nca.Credentials(username="reader", password=password)
                    bp = nca.Blueprint(registries=[nca.Registry("registry", "https://registry.test", auth=credentials)])
                    calls = (bp.to_dict, bp.validate, lambda: bp.save(target),
                             lambda: cluster.plan(bp), lambda: cluster.apply(bp))
                    for call in calls:
                        with self.subTest(password_type=type(password), call=calls.index(call)):
                            with self.assertRaises(nca.ValidationError):
                                call()
                            self.assertFalse(target.exists())
                            self.assertEqual(len(requests), before)
                            emit("PYSEC-007", password_type=type(password).__name__,
                                 case=calls.index(call), requests=0, files=0)

    def test_PYCOR_007_storage_driver_dataclass(self):
        driver = nca.StorageDriver("hostpath", path="/mnt/share")
        self.assertTrue(is_dataclass(driver))
        self.assertEqual(deepcopy(driver), driver)
        self.assertEqual(pickle.loads(pickle.dumps(driver)), driver)
        emit("PYCOR-007", class_name="StorageDriver", dataclass=True, deepcopy=True, pickle=True)

    def test_PYCOR_005_round_trip_preserves_lifecycle_command_semantics(self):
        drain = nca.Lifecycle(on_drain="echo drained", drain_timeout="250ms")
        pod = nca.Pod("web", "busybox:stable", lifecycle=drain, replicas=0)
        bp = nca.Blueprint(apps=[nca.App("review", pods=[pod])])
        self.assertEqual(nca.Blueprint.from_dict(bp.to_dict()), bp)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "blueprint.json"
            bp.save(path)
            self.assertEqual(nca.Blueprint.load(path), bp)
        emit("PYCOR-005", lifecycle="argv equivalent", drain_timeout="250ms", round_trips=2)

    def test_PYCOR_008_cpu_type_is_preserved_in_apply(self):
        def script(request):
            if request.path == "/v1/blueprint":
                return answer({"revision": 19})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                for cpu in (0, 1, 2, 0.25, 2.5):
                    pod = nca.Pod("web", "busybox:stable", resources=nca.Resources(cpu=cpu, memory="8Gi"),
                                  lifecycle=nca.Lifecycle(drain_timeout="250ms"), replicas=0)
                    bp = nca.Blueprint(apps=[nca.App("review", pods=[pod], resources=nca.Capacity(cpu=cpu))])
                    self.assertEqual(nca.Blueprint.from_dict(bp.to_dict()), bp)
                    cluster.apply(bp)
                    wire = requests[-1].json()["apps"][0]
                    for resources in (wire["resources"], wire["pods"][0]["resources"]):
                        self.assertEqual(resources["cpu"], cpu)
                        self.assertIs(type(resources["cpu"]), type(cpu))
                    self.assertEqual(wire["pods"][0]["resources"]["memory"], "8Gi")
                    self.assertEqual(wire["pods"][0]["lifecycle"]["drain_timeout"], "250ms")
                    emit("PYCOR-008", cpu=cpu, cpu_type=type(cpu).__name__, path=requests[-1].path)

    def test_PYEDGE_010_unknown_blueprint_response_field(self):
        document = nca.Blueprint(apps=[nca.App("review")])

        def script(request):
            if request.path == "/v1/blueprint":
                return answer({**document.to_dict(), "future_feature": {"queued": 42}})
            if request.path == "/v1/resources":
                return answer({"capacity": {"cpu": "not-a-number"}})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, _):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                self.assertEqual(cluster.blueprint.get(), document)
                with self.assertRaises(nca.TransportError):
                    cluster.resources()
                emit("PYEDGE-010", route="/v1/blueprint", unknown_fields=1, known_fields_preserved=True)
                emit("PYCMP-003", route="/v1/resources", wrong_cpu_type="str", error="TransportError")

    def test_PYEDGE_001_disconnect_interrupts_logs_and_watch(self):
        route = "/v1/apps/app/pods/web/instances"
        stream_paths = (route + "/0/logs", "/v1/events")
        observed_end = {path: threading.Event() for path in stream_paths}
        streams_closed = {}

        def stream_line(handler, payload):
            handler.send_response(200)
            handler.send_header("Content-Length", "4096")
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
            peer_closed = False
            try:
                handler.connection.settimeout(4.0)
                peer_closed = handler.rfile.read(1) == b""
            except (ConnectionResetError, ssl.SSLEOFError):
                peer_closed = True
            except OSError:
                pass
            path = handler.path.split("?", 1)[0]
            streams_closed[path] = peer_closed
            observed_end[path].set()

        def script(request):
            path = urlsplit(request.path).path
            if path == "/v1/apps/app":
                return answer({"name": "app"})
            if path == "/v1/apps/app/pods/web":
                return answer({"name": "web", "image": "busybox:stable"})
            if path == route:
                return answer([{"name": "web-0"}])
            if path == route + "/0/logs":
                return lambda handler: stream_line(handler, b'{"line":"first"}\n')
            if path == "/v1/events":
                return lambda handler: stream_line(handler, b'{"seq":41,"type":"pod.ready"}\n')
            return bootstrap(request)

        def continue_stream(iterator):
            try:
                next(iterator)
            except (StopIteration, nca.TransportError):
                return
            raise AssertionError("stream continued after disconnect")

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster, ThreadPoolExecutor(2) as pool:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                log = instance.logs(follow=True)
                watch = cluster.watch()
                self.assertEqual(next(log), "first")
                self.assertEqual(next(watch).cursor, 41)
                futures = [pool.submit(continue_stream, iterator) for iterator in (log, watch)]
                before = len(requests)
                start = time.monotonic()
                cluster.disconnect()
                for future in futures:
                    future.result(timeout=max(0.0, start + 2.0 - time.monotonic()))
                for finished in observed_end.values():
                    self.assertTrue(finished.wait(timeout=max(0.0, start + 2.0 - time.monotonic())))
                self.assertLess(time.monotonic() - start, 2)
                self.assertEqual(streams_closed, dict.fromkeys(stream_paths, True))
                for call in (cluster.status, lambda: next(instance.logs()), lambda: next(cluster.watch())):
                    with self.assertRaises(nca.TransportError):
                        call()
                self.assertEqual(len(requests), before)
                cluster.disconnect()
                emit("PYEDGE-001", blocked_streams=2, socket_peers_closed=2, new_requests=0,
                     elapsed_s=time.monotonic() - start)

    def test_PYCOR_018_scale_patch_and_partial_update_cas(self):
        version = 19
        route = "/v1/apps/app/pods/web"
        spec = {"name": "web", "image": "busybox:stable", "env": {"MARKER": "before"}}

        def script(request):
            if request.path == "/v1/apps/app":
                return answer({"name": "app"})
            if request.path == route and request.method == "GET":
                return answer({"spec": spec, "version": version, "generation": 4})
            if request.path == route + ":scale":
                return answer({"revision": 20})
            if request.path == route and request.method == "PUT":
                if request.headers.get("If-Match") != str(version):
                    return error(409, "conflict")
                return answer({"version": version + 1})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                pod = cluster.apps.get("app").pods.get("web")
                version = 20
                before = len(requests)
                pod.scale(4)
                self.assertEqual([(r.method, r.path, r.json()) for r in requests[before:]],
                                 [("POST", route + ":scale", {"replicas": 4})])
                with self.assertRaises(nca.ConflictError):
                    pod.update(image="busybox:latest")
                self.assertEqual(len(requests) - before, 2)
                self.assertEqual(requests[-1].method, "PUT")
                self.assertEqual(requests[-1].headers.get("If-Match"), "19")
                self.assertEqual(requests[-1].json()["image"], "busybox:latest")
                self.assertEqual(pod.spec.image, "busybox:stable")
                emit("PYCOR-018", scale_fields=list(requests[before].json()), if_match=19,
                     server_version=20, update_requests=1, stale_conflict=True)

    def test_PYCOR_016_diff_uses_one_request_and_only_falls_back_when_route_is_absent(self):
        state = "available"
        blueprint = nca.Blueprint(apps=[nca.App("review")])
        selected = "/v1/blueprint/diff/17"

        def script(request):
            route = urlsplit(request.path).path
            if route == selected:
                if state == "older daemon":
                    return answer({"error": {"code": "not_found", "message": "no such route"}}, 404)
                if state == "missing revision":
                    return answer({"error": {"code": "not_found", "message": "revision 17 not found"}}, 404)
                return answer({"changes": [{"action": "create", "kind": "app", "name": "review"}]})
            if route == "/v1/blueprint/history":
                return answer({"items": [{"revision": 17, "blueprint": blueprint.to_dict()}]})
            if route == "/v1/blueprint/plan":
                return answer({"changes": []})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                self.assertEqual(cluster.blueprint.diff(nca.Revision(17)).changes[0].name, "review")
                self.assertEqual([(r.method, r.path) for r in requests[before:]], [("GET", selected)])
                before = len(requests)
                state = "missing revision"
                with self.assertRaises(nca.NotFoundError):
                    cluster.blueprint.diff(17)
                self.assertEqual([(r.method, r.path) for r in requests[before:]], [("GET", selected)])
                before = len(requests)
                state = "older daemon"
                self.assertTrue(cluster.blueprint.diff(17).empty)
                attempted = [(r.method, urlsplit(r.path).path) for r in requests[before:]]
                self.assertEqual(attempted, [("GET", selected), ("GET", "/v1/blueprint/history"),
                                             ("POST", "/v1/blueprint/plan")])
                emit("PYCOR-016", route=selected, current_daemon_requests=1,
                     current_missing_revision_requests=1, legacy_attempts=attempted)

    def test_PYCOR_016_committed_etag_keeps_sequential_updates_at_one_request(self):
        version = 18
        image = "busybox:stable"
        legacy = False
        base = "/v1/apps/app/pods"
        route = f"{base}/web"

        def script(request):
            nonlocal version, image
            if request.path == "/v1/apps/app":
                return answer({"name": "app"})
            if request.method == "GET" and request.path == route:
                return answer({"spec": {"name": "web", "image": image}, "version": version})
            if request.path in {base, route} and request.method in {"POST", "PUT"}:
                if request.method == "PUT" and request.headers.get("If-Match") != str(version):
                    return error(409, "conflict")
                version += 1
                image = request.json()["image"]
                revision = json.dumps({"type": "revision", "revision": 20}).encode()
                return Reply(body=revision, headers=None if legacy else {"ETag": f'"{version}"'})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                pods = cluster.apps.get("app").pods
                pod = pods.create(nca.Pod("web", "busybox:stable"))
                before = len(requests)
                self.assertEqual(cluster.pods.get("app/web").name, "web")
                self.assertEqual([r.path for r in requests[before:]], [route])
                for expected, tag in ((19, "latest"), (20, "1.37")):
                    before = len(requests)
                    pod.update(image=f"busybox:{tag}")
                    self.assertEqual(len(requests) - before, 1)
                    self.assertEqual(requests[-1].headers.get("If-Match"), str(expected))
                stale = pods.get("web")
                pod.update(image="busybox:v4")
                before = len(requests)
                with self.assertRaises(nca.ConflictError):
                    stale.update(image="busybox:v5")
                self.assertEqual(len(requests) - before, 1)
                legacy = True
                pod.update(image="busybox:v6")
                before = len(requests)
                pod.update(image="busybox:v7")
                self.assertEqual([r.method for r in requests[before:]], ["GET", "PUT"])
                emit("PYCOR-016", case="versioned partial writes", new_api_writes=2,
                     requests_per_write=1, stale_conflict_requests=1, legacy_requests=2)

    def test_PYCOR_019_preserves_ten_thousand_log_lines(self):
        route = "/v1/apps/app/pods/web/instances"
        sample = [(b"first\n", "first"), (b"\n", ""), (b"alpha\r\n", "alpha"),
                  ("東京🙂\n".encode(), "東京🙂"), (b"broken\xff\n", "broken�")]
        records = sample * 1999 + [(b"q" * (16 * 1024) + b"\n", "q" * (16 * 1024))] * 5

        def script(request):
            path = urlsplit(request.path).path
            if path == "/v1/apps/app":
                return answer({"name": "app"})
            if path == "/v1/apps/app/pods/web":
                return answer({"name": "web", "image": "busybox:stable"})
            if path == route:
                return answer([{"name": "web-0"}])
            if path == route + "/0/logs":
                return Reply(body=b"".join(wire for wire, _ in records))
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                before = len(requests)
                actual = list(instance.logs())
                self.assertEqual(len(actual), 10_000)
                self.assertTrue(actual == [expected for _, expected in records])
                self.assertEqual(len(requests) - before, 1)
                emit("PYCOR-019", lines=len(actual), empty_lines=actual.count(""),
                     maximum_line_bytes=16 * 1024, requests=1)

    def test_PYCOR_015_image_reference_and_registry_wire(self):
        digest = "sha256:" + "ab" * 32
        alt_digest = "sha256:" + "01" * 32
        repositories = ((None, "busybox"), (None, "owner/image"), ("localhost", "app"),
                        ("registry.test", "team/app"), ("reg:5000", "deep/team/app"))
        suffixes = ((None, None), ("v1", None), ("v1.2", None),
                    (None, digest), ("v1", digest), ("test-release", alt_digest))
        for (registry, repository), (tag, content_hash) in product(repositories, suffixes):
            prefix = f"{registry}/{repository}" if registry else repository
            ref = prefix + (f":{tag}" if tag else "") + (f"@{content_hash}" if content_hash else "")
            with self.subTest(reference=ref):
                image = nca.Image(ref)
                self.assertEqual((image.registry, image.repository, image.tag, image.digest),
                                 (registry, repository, tag, content_hash))
                self.assertEqual(str(image), ref)
                self.assertEqual(str(image.with_tag("latest")), f"{prefix}:latest")
                self.assertEqual(str(image.with_digest(alt_digest)),
                                 prefix + (f":{tag}" if tag else "") + f"@{alt_digest}")
                self.assertEqual(str(image), ref)
                emit("PYCOR-015", reference=ref, registry=registry, repository=repository,
                     tag=tag, digest=content_hash)
        deny = False

        def script(request):
            if request.path == "/v1/images:resolve":
                return answer({"digest": digest})
            if request.path == "/v1/registries/review:test":
                return error(401, "unauthenticated") if deny else answer({"ok": True})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                before = len(requests)
                self.assertEqual(str(cluster.images.resolve(nca.Image("reg:5000/app:v1"))),
                                 f"reg:5000/app:v1@{digest}")
                self.assertEqual(requests[-1].json(), {"image": "reg:5000/app:v1"})
                self.assertEqual(cluster.registries.test("review"), {"ok": True})
                deny = True
                with self.assertRaises(nca.AuthenticationError):
                    cluster.registries.test("review")
                emit("PYCOR-015", routes=[request.path for request in requests[before:]], authentication_failure=True)

    def test_PYCOR_014_status_values_are_held_and_detached(self):
        state = "Ready"
        revision = 12

        def script(request):
            if request.path == "/v1/status":
                return answer({**STATUS, "revision": revision})
            if request.path == "/v1/apps/app":
                return answer({"name": "app"})
            if request.path == "/v1/apps/app/pods/web":
                return answer({"name": "web", "image": "busybox:stable",
                               "state": state, "instances": [{"name": "web-0"}]})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                status = cluster.status()
                pod = cluster.apps.get("app").pods.get("web")
                snapshot = pod.status()
                before = len(requests)
                status.voters.append("other")
                status.raw["voters"].clear()
                snapshot.instances[0]["name"] = "modified"
                snapshot.get("instances").clear()
                snapshot.raw["instances"].clear()
                for owner, names in ((status, ("id", "voters", "revision", "raw")),
                                     (snapshot, ("state", "instances", "raw"))):
                    for attr in names:
                        with self.assertRaises(AttributeError):
                            setattr(owner, attr, None)
                        with self.assertRaises(AttributeError):
                            delattr(owner, attr)
                self.assertEqual(status.voters, ["m1"])
                self.assertEqual(snapshot.instances, [{"name": "web-0"}])
                self.assertEqual(len(requests), before)
                state, revision = "Stopped", 13
                self.assertEqual(pod.status().state, "Stopped")
                self.assertEqual(cluster.status().revision, 13)
                self.assertEqual((snapshot.state, status.revision), ("Ready", 12))
                emit("PYCOR-014", objects=2, protected_attributes=7, mutation_effects=0,
                     local_read_requests=0, new_server_values_visible=True)

    def test_PYEDGE_002_PYEDGE_003_damaged_profiles(self):
        audit_enabled = False
        socket_events = []

        def audit(event, _):
            if audit_enabled and event.startswith("socket."):
                socket_events.append(event)

        sys.addaudithook(audit)
        valid = {"contexts": {"profile": {"endpoint": "localhost:7400", "token": "synthetic"}}}
        cases = {
            "absent": (None, nca.NotFoundError),
            "missing name": (b'{"contexts":{}}', nca.NotFoundError),
            "empty": (b"", nca.ValidationError),
            "without token": (b'{"contexts":{"profile":{"endpoint":"localhost:7400"}}}', nca.ValidationError),
            "without endpoint": (b'{"contexts":{"profile":{"token":"synthetic"}}}', nca.ValidationError),
            "wrong token": (b'{"contexts":{"profile":{"endpoint":"localhost:7400","token":42}}}',
                            nca.ValidationError),
            "truncated": (b'{"contexts":', nca.ValidationError),
            "array": (b"[]", nca.ValidationError),
            "string": (b'"contexts"', nca.ValidationError),
            "random bytes": (random.Random(42).randbytes(1 << 20), nca.ValidationError),
            "directory": ("directory", nca.ValidationError),
            "mode 000": (json.dumps(valid).encode(), nca.ValidationError),
            "UTF-16": (json.dumps(valid).encode("utf-16"), nca.ValidationError),
        }
        with endpoint(self.cert, bootstrap) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                for case, (payload, exc) in cases.items():
                    if case == "mode 000" and (os.name != "posix" or os.getuid() == 0):
                        continue
                    with self.subTest(case=case), tempfile.TemporaryDirectory() as config:
                        with patch.dict(os.environ, {"XDG_CONFIG_HOME": config}):
                            path = Path(config) / "nca" / "contexts.json"
                            path.parent.mkdir()
                            if payload == "directory":
                                path.mkdir()
                            elif payload is not None:
                                path.write_bytes(payload)
                            if case == "mode 000":
                                path.chmod(0)
                            before = len(requests)
                            audit_enabled = True
                            try:
                                for load in (nca.Cluster.load_profile, nca.Credentials.load):
                                    with self.assertRaises(exc) as caught:
                                        load("profile")
                                    self.assertIn("profile", str(caught.exception))
                                    self.assertIn(str(path), str(caught.exception))
                            finally:
                                audit_enabled = False
                            self.assertEqual(len(requests), before)
                            self.assertEqual(socket_events, [])
                            emit("PYEDGE-002", case=case, loaders=2, expected=exc.__name__, requests=0, socket_events=0)
                            if case in {"truncated", "array", "string", "random bytes", "mode 000", "UTF-16"}:
                                before_hash = hashlib.sha256(payload).hexdigest()
                                for _ in range(3):
                                    with self.assertRaises(nca.ValidationError) as caught:
                                        cluster.save_profile("primary")
                                    self.assertIn(str(path), str(caught.exception))
                                    self.assertEqual(list(path.parent.iterdir()), [path])
                                if case == "mode 000":
                                    path.chmod(0o600)
                                after_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                                self.assertEqual(before_hash, after_hash)
                                emit("PYEDGE-003", case=case, attempts=3, sha256_before=before_hash,
                                     sha256_after=after_hash, temporary_files=0)
                with tempfile.TemporaryDirectory() as config, patch.dict(os.environ, {"XDG_CONFIG_HOME": config}):
                    path = Path(config) / "nca" / "contexts.json"
                    path.parent.mkdir()
                    contexts = {f"profile-{index}": {"endpoint": "localhost:7400", "token": f"fixture-{index}"}
                                for index in range(3)}
                    path.write_text(json.dumps({"current": "profile-0", "contexts": contexts}), encoding="utf-8")
                    cluster.save_profile("primary")
                    updated = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(updated["current"], "profile-0")
                    self.assertEqual(set(updated["contexts"]), {*contexts, "primary"})
                    self.assertEqual({name: updated["contexts"][name] for name in contexts}, contexts)
                    emit("PYEDGE-003", kept_original_contexts=3, saved_contexts=4, current_profile_preserved=True)

    def test_PYEDGE_002_truncated_json_never_escapes(self):
        with tempfile.TemporaryDirectory() as config, patch.dict(os.environ, {"XDG_CONFIG_HOME": config}):
            path = Path(config) / "nca" / "contexts.json"
            path.parent.mkdir()
            path.write_text('{"contexts":', encoding="utf-8")
            try:
                with self.assertRaises(nca.ValidationError):
                    nca.Credentials.load("profile")
            except json.JSONDecodeError:
                self.fail("a bare JSONDecodeError escaped the profile loader")

    def test_PYSEC_005_profile_files_are_private_and_replaced_atomically(self):
        # Profile saving is a local operation. Construct the session without
        # authenticating a remote endpoint so the file check runs independently.
        with nca.Cluster(["https://127.0.0.1:7400"], self.credentials) as cluster:
            if os.name == "nt":
                with tempfile.TemporaryDirectory() as config, patch.dict(os.environ, {"XDG_CONFIG_HOME": config}):
                    cluster.save_profile("primary")
                    path = Path(config) / "nca" / "contexts.json"
                    acl = subprocess.run(["icacls", str(path)], capture_output=True, check=True, text=True,
                                         timeout=15).stdout
                    actual = subprocess.run(
                        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                         "[System.IO.File]::GetAccessControl($env:SDK_PROFILE_PATH).GetAccessRules("
                         "$true, $true, [System.Security.Principal.SecurityIdentifier]) | ForEach-Object {"
                         " $_.IdentityReference.Value"
                         " }"],
                        env={**os.environ, "SDK_PROFILE_PATH": str(path)}, capture_output=True, text=True,
                        check=True, timeout=15,
                    ).stdout.splitlines()
                    self.assertEqual(set(actual), {"S-1-3-4", "S-1-5-18", "S-1-5-32-544"})
                    self.assertNotIn("(I)", acl)
                    self.assertEqual(nca.Credentials.load("primary").token, self.credentials.token)
                    emit("PYSEC-005", platform="Windows", principals=sorted(actual), inherited=False)
                return

            for umask in (0o000, 0o022):
                with self.subTest(umask=oct(umask)), tempfile.TemporaryDirectory() as config:
                    with patch.dict(os.environ, {"XDG_CONFIG_HOME": config}):
                        self._check_posix_profile(cluster, Path(config) / "nca" / "contexts.json", umask)

    def _check_posix_profile(self, cluster, path, umask):
        old_mask = os.umask(umask)
        try:
            cluster.save_profile("primary")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode) & 0o022, 0)
            path.chmod(0o644)
            cluster.save_profile("primary")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            stop = threading.Event()
            observations = []

            def observe():
                while not stop.is_set():
                    try:
                        mode = stat.S_IMODE(path.stat().st_mode)
                        json.loads(path.read_text(encoding="utf-8"))
                        observations.append(mode)
                    except (OSError, ValueError):
                        observations.append(None)
                    stop.wait(0.001)

            watcher = threading.Thread(target=observe, daemon=True)
            watcher.start()
            try:
                for _ in range(100):
                    cluster.save_profile("primary")
            finally:
                stop.set()
                watcher.join(2)
            self.assertFalse(watcher.is_alive())
            self.assertTrue(observations)
            self.assertEqual(set(observations), {0o600})
            emit("PYSEC-005", platform=os.name, umask=oct(umask), atomic_saves=100,
                 observed= len(observations), modes=["0600"], loose_original_tightened=True)
        finally:
            os.umask(old_mask)

    def test_PYFT_007_wait_deadline_uses_exact_base_error(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            address = f"127.0.0.1:{reserved.getsockname()[1]}"
            start = time.monotonic()
            with self.assertRaises(nca.ContainerAppsError) as caught:
                nca.Cluster.wait_for(address, self.credentials, "500ms")
            elapsed = time.monotonic() - start
            self.assertIs(type(caught.exception), nca.ContainerAppsError)
            self.assertIn(address, str(caught.exception))
            self.assertGreaterEqual(elapsed, 0.5)
            self.assertLess(elapsed, 2.0)
            emit("PYFT-007", wait="Cluster.wait_for", deadline_s=0.5, elapsed_s=elapsed)

    def test_PYFT_007_all_waits_share_bounds_and_transient_handling(self):
        unavailable_status = False
        job_state = "pending"
        temporary_job_failure = False

        def script(request):
            nonlocal temporary_job_failure
            path = urlsplit(request.path).path
            if path == "/v1/status" and unavailable_status:
                return error(503, "unavailable")
            if path in {"/v1/apps", "/v1/apps/app"}:
                return answer({"items": [{"name": "app"}]} if path == "/v1/apps" else {"name": "app"})
            if path == "/v1/apps/app/pods":
                return answer({"items": [{"name": "web", "image": "busybox:stable", "replicas": 1}]})
            if path == "/v1/apps/app/pods/web/instances":
                return answer([{"name": "web-0", "status": "Pending"}])
            if path == "/v1/apps/app/jobs":
                return answer({"id": "run", "state": "pending"})
            if path == "/v1/apps/app/jobs/run":
                if temporary_job_failure:
                    temporary_job_failure = False
                    return error(503, "unavailable")
                if job_state == "deleted":
                    return error(404, "not_found")
                return answer({"id": "run", "state": job_state})
            return bootstrap(request)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                run = cluster.apps.get("app").jobs.create(nca.Job("task", "busybox:stable"))
                unavailable_status = True
                cases = {
                    "connect": lambda: nca.Cluster.wait_for(address, self.credentials, "200ms"),
                    "ready": lambda: cluster.wait_ready("200ms"),
                    "machines": lambda: cluster.machines.wait_for(count=4, timeout="200ms"),
                    "job": lambda: run.wait("200ms"),
                }
                for name, wait in cases.items():
                    with self.subTest(wait=name):
                        start = time.monotonic()
                        with self.assertRaises(nca.ContainerAppsError) as caught:
                            wait()
                        self.assertIs(type(caught.exception), nca.ContainerAppsError)
                        elapsed = time.monotonic() - start
                        self.assertGreaterEqual(elapsed, 0.2)
                        self.assertLess(elapsed, 1)
                        emit("PYFT-007", operation=name, deadline_s=0.2, elapsed_s=elapsed)
                temporary_job_failure = True
                job_state = "succeeded"
                before = len(requests)
                self.assertIs(run.wait("2s"), run)
                self.assertEqual(len(requests) - before, 2)
                job_state = "deleted"
                before = len(requests)
                with self.assertRaises(nca.NotFoundError):
                    run.wait("2s")
                self.assertEqual(len(requests) - before, 1)
                cluster.disconnect()
                for wait in (cluster.wait_ready, cluster.machines.wait_for, run.wait):
                    with self.assertRaises(nca.TransportError):
                        wait()

    def test_PYFT_010_trimmed_cursor(self):
        floor = 10

        def script(request):
            parts = urlsplit(request.path)
            if parts.path != "/v1/events":
                return bootstrap(request)
            query = parse_qs(parts.query)
            if "cursor" not in query:
                return Reply(body=b'{"seq":13,"type":"pod.ready"}\n', close=True)
            cursor = int(query["cursor"][0])
            if cursor < floor:
                return answer({"error": {"code": "not_found", "request_id": "fixture-request",
                                         "message": f"cursor {cursor} precedes oldest kept event {floor}"}}, 404)
            return Reply(body=b'{"seq":11,"type":"pod.ready"}\n', content_length=128, close=True)

        async def async_first(cluster):
            with cluster.watch(cursor=9) as watch:
                return await anext(watch)

        async def async_reconnect(cluster):
            nonlocal floor
            floor = 10
            with cluster.watch(cursor=10) as watch:
                self.assertEqual((await anext(watch)).cursor, 11)
                floor = 12
                with self.assertRaisesRegex(nca.NotFoundError, "cursor 11"):
                    await anext(watch)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                for i in range(20):
                    with self.subTest(run=i):
                        floor = 10
                        before = len(requests)
                        started = time.monotonic()
                        with cluster.watch(cursor=9) as watch, self.assertRaisesRegex(nca.NotFoundError, "cursor 9"):
                            next(watch)
                        elapsed = time.monotonic() - started
                        self.assertLess(elapsed, 2.0)
                        with self.assertRaisesRegex(nca.NotFoundError, "cursor 9"):
                            asyncio.run(async_first(cluster))
                        with self.assertRaisesRegex(nca.NotFoundError, "cursor 9"):
                            list(cluster.events.list(cursor=9))
                        with cluster.watch(cursor=10) as watch:
                            self.assertEqual(next(watch).cursor, 11)
                            floor = 12
                            with self.assertRaisesRegex(nca.NotFoundError, "cursor 11"):
                                next(watch)
                        asyncio.run(async_reconnect(cluster))
                        emit("PYFT-010", repeat=i, routes=[r.path for r in requests[before:]],
                             elapsed_s=elapsed, sync_reconnect_raised=True, async_reconnect_raised=True)

    def test_PYSEC_001_custom_ca_and_hostname_are_checked(self):
        with endpoint(self.cert, bootstrap) as (address, requests):
            with self.assertRaises(nca.TransportError):
                nca.Cluster.connect(address, nca.Credentials.from_token("synthetic-fixture-token"))
            self.assertFalse(requests)
            wrong_host = address.replace("127.0.0.1", "localhost")
            with self.assertRaises(nca.TransportError):
                nca.Cluster.connect(wrong_host, self.credentials)
            self.assertFalse(requests)
            with nca.Cluster.connect(address, self.credentials) as cluster:
                self.assertEqual(cluster.status().id, STATUS["id"])
            emit("PYSEC-001", trusted_requests=len(requests), wrong_host_requests=0, untrusted_requests=0)

    def test_PYSEC_001_three_endpoint_tls_policy_on_connect_failover_and_watch(self):
        def watch_script(request):
            if urlsplit(request.path).path == "/v1/events":
                previous = parse_qs(urlsplit(request.path).query).get("cursor", ["20"])[0]
                seq = int(previous) + 1
                return Reply(body=f'{{"seq":{seq},"type":"app.started"}}\n'.encode(), close=True)
            reply = bootstrap(request)
            return Reply(reply.status, reply.body, close=True)

        with tempfile.TemporaryDirectory() as work, socket.socket() as vacant:
            vacant.bind(("127.0.0.1", 0))
            refused = f"127.0.0.1:{vacant.getsockname()[1]}"
            work = Path(work)
            other = certificates(work / "other-ca")
            cases = {
                "other_ca": other,
                "self_signed": certificates(work / "self-signed", self_signed=True),
                "expired": certificates(work / "expired", issuer=self.cert[0], expired=True),
                "wrong_ip": certificates(work / "wrong-ip", issuer=self.cert[0], san="IP:127.0.0.2"),
                "right_ip": self.cert,
            }
            custom_ca = self.cert[0].read_text(encoding="ascii")
            policies = {
                "default": ({}, ssl._create_default_https_context),
                "env_override": ({"PYTHONHTTPSVERIFY": "0"}, ssl._create_default_https_context),
                "global_override": ({}, ssl._create_unverified_context),
                "combined_override": ({"PYTHONHTTPSVERIFY": "0", "SSL_CERT_FILE": str(other[0])},
                                      ssl._create_unverified_context),
            }
            for policy, (environment, global_context) in policies.items():
                with patch.dict(os.environ, environment), patch.object(ssl, "_create_default_https_context",
                                                                        global_context):
                    creds = nca.Credentials.from_token("synthetic-fixture-token", ca=custom_ca)
                    for label, cert in cases.items():
                        allowed = label == "right_ip"
                        with self.subTest(policy=policy, certificate=label):
                            dropped = False
                            with endpoint(cert, watch_script) as (candidate, requests):
                                if allowed:
                                    with nca.Cluster.connect([refused, candidate, refused], creds) as cluster:
                                        self.assertEqual(cluster.status().id, STATUS["id"])
                                else:
                                    with self.assertRaises(nca.TransportError):
                                        nca.Cluster.connect([refused, candidate, refused], creds)
                                    self.assertEqual(requests, [])
                                    if label == "other_ca" and policy == "combined_override":
                                        system = nca.Credentials.from_token("synthetic-fixture-token")
                                        with nca.Cluster.connect(candidate, system) as client:
                                            self.assertEqual(client.status().id, STATUS["id"])
                                        requests.clear()

                                def first(request):
                                    if dropped:
                                        return None
                                    return watch_script(request)

                                with endpoint(self.cert, first) as (initial, _):
                                    with nca.Cluster.connect([initial, candidate, refused], creds) as cluster:
                                        with cluster.watch(cursor=20) as watch:
                                            self.assertEqual(next(watch).cursor, 21)
                                            dropped = True
                                            if allowed:
                                                self.assertEqual(cluster.status().id, STATUS["id"])
                                                self.assertEqual(next(watch).cursor, 22)
                                                self.assertTrue(any("cursor=21" in r.path for r in requests))
                                                self.assertTrue(all(r.headers.get("Authorization") ==
                                                                    "Bearer synthetic-fixture-token"
                                                                    for r in requests))
                                            else:
                                                with self.assertRaises(nca.TransportError):
                                                    cluster.status()
                                                # Only accelerate backoff; the TLS handshakes remain real.
                                                with patch("nabedra_container_apps.handles.time.sleep"):
                                                    with self.assertRaises(nca.TransportError):
                                                        next(watch)
                                                self.assertEqual(requests, [])
                                emit("PYSEC-001", policy=policy, certificate=label, allowed=allowed,
                                     requests=len(requests), stages=3)

    def test_PYCMP_005_strict_mode_refuses_leaf_without_aki(self):
        context = ssl.create_default_context()
        if not context.verify_flags & ssl.VERIFY_X509_STRICT:
            self.skipTest("checks CPython versions whose default policy includes X.509 strict mode")
        with tempfile.TemporaryDirectory() as directory:
            cert = certificates(directory, authority_id=False)
            with endpoint(cert, bootstrap) as (address, requests):
                credential = nca.Credentials.from_token("synthetic-fixture-token", ca=str(cert[0]))
                with self.assertRaisesRegex(nca.TransportError, "[Aa]uthority [Kk]ey [Ii]dentifier"):
                    nca.Cluster.connect(address, credential)
                self.assertFalse(requests)
                emit("PYCMP-005", strict=True, leaf_has_aki=False, received_http_requests=0)


if __name__ == "__main__":
    unittest.main()
