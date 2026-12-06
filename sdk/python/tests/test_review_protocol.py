"""Code-review witnesses through normal SDK entry points, over real HTTPS."""

import asyncio
from itertools import product
import json
import ssl
import tempfile
import time
import unittest
from urllib.parse import parse_qs, urlsplit

import nabedra_container_apps as nca

from review_wire import Reply, answer, certificates, emit, endpoint, error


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

    def test_PYFT_010_trimmed_cursor(self):
        floor = 10

        def script(request):
            parts = urlsplit(request.path)
            if parts.path != "/v1/events":
                return bootstrap(request)
            query = parse_qs(parts.query)
            cursor = int(query["cursor"][0])
            if cursor < floor:
                return error(404, "not_found")
            return Reply(body=b'{"seq":11,"type":"pod.ready"}\n', close=True)

        async def async_first(cluster):
            with cluster.watch(cursor=9) as watch:
                return await anext(watch)

        with endpoint(self.cert, script) as (address, requests):
            with nca.Cluster.connect(address, self.credentials) as cluster:
                for i in range(20):
                    with self.subTest(run=i):
                        floor = 10
                        before = len(requests)
                        started = time.monotonic()
                        with cluster.watch(cursor=9) as watch, self.assertRaises(nca.NotFoundError):
                            next(watch)
                        self.assertLess(time.monotonic() - started, 2.0)
                        with self.assertRaises(nca.NotFoundError):
                            asyncio.run(async_first(cluster))
                        with self.assertRaises(nca.NotFoundError):
                            list(cluster.events.list(cursor=9))
                        with cluster.watch(cursor=10) as watch:
                            self.assertEqual(next(watch).cursor, 11)
                            floor = 12
                            with self.assertRaises(nca.NotFoundError):
                                next(watch)
                        emit("PYFT-010", repeat=i, routes=[r.path for r in requests[before:]])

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

    def test_PYCMP_005_strict_mode_refuses_leaf_without_aki(self):
        context = ssl.create_default_context()
        if not context.verify_flags & ssl.VERIFY_X509_STRICT:
            self.skipTest("checks CPython versions whose default policy includes X.509 strict mode")
        with tempfile.TemporaryDirectory() as directory:
            cert = certificates(directory, authority_id=False)
            with endpoint(cert, bootstrap) as (address, requests):
                credential = nca.Credentials.from_token("synthetic-fixture-token", ca=str(cert[0]))
                with self.assertRaises(nca.TransportError):
                    nca.Cluster.connect(address, credential)
                self.assertFalse(requests)
                emit("PYCMP-005", strict=True, leaf_has_aki=False, received_http_requests=0)


if __name__ == "__main__":
    unittest.main()
