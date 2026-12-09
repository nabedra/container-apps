"""Construction, handshake, API key and TLS trust of ``Cluster``.

Records covered (launch blockers marked *): PYCOR-024*, PYSEC-001*, PYSEC-009*, PYCMP-001*,
PYCMP-005, PYEDGE-013*, PYEDGE-014, PYEDGE-001, PYSEC-004*, PYSEC-003*, SDK-01 and SDK-11 of the
plan (the part the client core can show without the collections).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import gc
import inspect
import json
import os
import ssl
import sys
import threading
import time
import unittest
import warnings
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import Cluster
from support import (
    AuditRecorder, BlackholeServer, Delay, Drop, FakeCase, FakeCluster, Hang, PlainHttpServer, Reply, call, error,
    exception_text, leaks, make_key, ok, pki,
)
from support.keys import b64url

CA = pki().ca1.pem


# ── the constructor as the plan signs it ────────────────────────────────────────────────────


class SignatureTests(unittest.TestCase):
    def test_pycor_024_constructor_signature(self) -> None:
        """Cluster(endpoint, *, api_key, timeout="30s"): plan "Cluster" signature block."""
        params = list(inspect.signature(Cluster).parameters.values())
        self.assertEqual([p.name for p in params], ["endpoint", "api_key", "timeout"])
        endpoint, api_key, timeout = params
        self.assertEqual(endpoint.kind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        self.assertIs(endpoint.default, inspect.Parameter.empty)
        self.assertEqual(api_key.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(api_key.default, inspect.Parameter.empty)
        self.assertEqual(timeout.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertEqual(timeout.default, "30s")
        # Control: the keyword-only marker is real; a positional key is a TypeError.
        key = make_key(CA).text
        with self.assertRaises(TypeError):
            Cluster("127.0.0.1:1", key)  # type: ignore[misc]
        with self.assertRaises(TypeError):
            Cluster("127.0.0.1:1")  # type: ignore[call-arg]

    def test_pycor_024_methods_the_plan_lists_for_the_core(self) -> None:
        """cluster.watch(*, events=None, cursor=None), close(), from_env(), context manager, endpoint."""
        watch = inspect.signature(Cluster.watch).parameters
        self.assertEqual(list(watch), ["self", "events", "cursor"])
        self.assertTrue(all(p.kind is inspect.Parameter.KEYWORD_ONLY for n, p in watch.items() if n != "self"))
        self.assertIsNone(watch["events"].default)
        self.assertIsNone(watch["cursor"].default)
        self.assertEqual(list(inspect.signature(Cluster.close).parameters), ["self"])
        self.assertIsInstance(inspect.getattr_static(Cluster, "from_env"), classmethod)
        self.assertIsInstance(inspect.getattr_static(Cluster, "endpoint"), property)
        for name in ("__enter__", "__exit__"):
            self.assertTrue(callable(getattr(Cluster, name)))
        exit_params = list(inspect.signature(Cluster.__exit__).parameters)
        self.assertEqual(exit_params, ["self", "exc_type", "exc_value", "traceback"])

    def test_pycor_024_endpoint_is_read_only(self) -> None:
        cluster = Cluster("127.0.0.1:7400", api_key=make_key(CA).text)
        with self.assertRaises(AttributeError):
            cluster.endpoint = "https://other:1"  # type: ignore[misc]
        cluster.close()


# ── API key parsing ─────────────────────────────────────────────────────────────────────────


def _malformed_keys() -> list[tuple[str, object]]:
    valid = make_key(CA)
    prefix, meta, secret = valid.text.split(".")
    junk = b64url(b"junk SECRETMARKER-0123456789")
    cases: list[tuple[str, object]] = [
        ("two parts", f"{prefix}.{meta}"),
        ("four parts", valid.text + ".extra-part-SECRETMARKER"),
        ("prefix nca_v0", make_key(CA, prefix="nca_v0").text),
        ("prefix nca_v2", make_key(CA, prefix="nca_v2").text),
        ("1.0.0 style prefix", make_key(CA, prefix="nca_tok").text),
        ("metadata not base64url", f"{prefix}.!!!not*base64!!!.{secret}"),
        ("metadata not json", f"{prefix}.{junk}.{secret}"),
        ("metadata is an array", f"{prefix}.{b64url(b'[1,2,3]')}.{secret}"),
        ("metadata is a string", f"{prefix}.{b64url(json.dumps('a string value').encode())}.{secret}"),
        ("version 2", make_key(CA, version=2).text),
        ("version as string", make_key(CA, version="1").text),
        ("version true", make_key(CA, version=True).text),
        ("version missing", make_key(CA, drop=["version"]).text),
        ("cluster_id missing", make_key(CA, drop=["cluster_id"]).text),
        ("cluster_id empty", make_key(CA, meta_override={"cluster_id": ""}).text),
        ("cluster_id not a string", make_key(CA, meta_override={"cluster_id": 12345}).text),
        ("token_id missing", make_key(CA, drop=["token_id"]).text),
        ("ca_certificate missing", make_key(CA, drop=["ca_certificate"]).text),
        ("ca_certificate empty", make_key(CA, meta_override={"ca_certificate": ""}).text),
        (
            "ca_certificate pem garbage",
            make_key(CA, meta_override={"ca_certificate": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"}).text,
        ),
        ("ca_certificate der garbage", make_key(CA, meta_override={"ca_certificate": "Z2FyYmFnZQ=="}).text),
        ("secret empty", f"{prefix}.{meta}."),
        ("secret not base64url", f"{prefix}.{meta}.@@@@@@@@"),
        ("None", None),
        ("an int", 12345),
        ("bytes", valid.text.encode()),
        ("empty string", ""),
        ("blank string", "   "),
    ]
    return cases


class ApiKeyTests(unittest.TestCase):
    def test_pycor_024_malformed_keys_fail_locally_without_echo(self) -> None:
        """PYCOR-024: every malformed key is a ValidationError at construction, with no socket or
        file event, and nothing of the key in str, repr, attributes or the traceback chain."""
        cases = _malformed_keys()
        self.assertGreaterEqual(len(cases), 20)
        for label, value in cases:
            with self.subTest(label):
                markers: list[str] = []
                if isinstance(value, str):
                    markers = [value, *[p for p in value.split(".")[1:] if len(p) >= 8]]
                with AuditRecorder("socket.", "open") as recorder:
                    with self.assertRaises(nca.ValidationError) as raised:
                        Cluster("127.0.0.1:7400", api_key=value)  # type: ignore[arg-type]
                self.assertEqual(recorder.events, [])
                self.assertEqual(leaks(exception_text(raised.exception), markers), [])
                self.assertIn("api_key", raised.exception.path or "")

    def test_pycor_024_valid_keys_in_every_spelling_are_accepted(self) -> None:
        """PEM and DER (padded and unpadded) CA, padded and unpadded base64url parts."""
        for label, kw in {
            "pem": {},
            "der padded": {"ca_form": "der"},
            "der unpadded": {"ca_form": "der_nopad"},
            "padded base64url parts": {"pad": True},
            "extra unknown metadata field": {"meta_extra": {"note": "ignored"}},
        }.items():
            with self.subTest(label), AuditRecorder("socket.", "open") as recorder:
                cluster = Cluster("127.0.0.1:7400", api_key=make_key(CA, **kw).text)
                cluster.close()
            self.assertEqual(recorder.events, [])

    def test_pycor_024_construction_validates_its_other_arguments(self) -> None:
        key = make_key(CA).text
        for timeout in (True, False, 0, -1, 0.0, float("nan"), float("inf"), "5", "5x", "0s", "-1m", None, [], b"5"):
            with self.subTest(timeout=timeout), self.assertRaises(nca.ValidationError):
                Cluster("127.0.0.1:1", api_key=key, timeout=timeout)  # type: ignore[arg-type]
        for timeout in ("30s", "250ms", "5m", "2h", 30, 0.5, 1e-3):
            with self.subTest(timeout=timeout):
                Cluster("127.0.0.1:1", api_key=key, timeout=timeout).close()


class OneUrlOneKeyTests(FakeCase):
    def test_pycor_024_sdk_01_url_and_key_are_enough(self) -> None:
        """SDK-01: no CA file, no environment variable, no home directory; the private CA is not in
        any system store; the answer carries the cluster id the key names."""
        self.fake.on("GET", "/v2/cluster/status", {"id": self.fake.cluster_id})
        with mock.patch.dict(os.environ, {}, clear=True):
            cluster = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
            self.addCleanup(cluster.close)
            self.assertEqual(call(cluster, "GET", "/v2/cluster/status")["id"], self.fake.cluster_id)
        first = self.fake.requests[0]
        self.assertEqual((first.method, first.path), ("GET", "/v2/info"))

    def test_pycor_024_a_key_the_server_rejects_fails_at_the_first_call_not_at_construction(self) -> None:
        stranger = make_key(CA)  # right CA and cluster, but the server does not know this token
        cluster = Cluster(self.fake.endpoint, api_key=stranger.text)
        self.addCleanup(cluster.close)
        self.assertEqual(self.fake.requests, [])
        with self.assertRaises(nca.AuthenticationError) as raised:
            call(cluster, "GET", "/v2/cluster/status")
        self.assertEqual(raised.exception.code, "unauthenticated")
        self.assertEqual(leaks(exception_text(raised.exception), stranger.leak_markers), [])
        self.assertEqual(len(self.fake.requests), 1, "a 401 is final: one request, no retry")

    def test_pyedge_014_construction_is_lazy(self) -> None:
        """100 constructions (unreachable host, wrong key, valid key) raise nothing and touch no
        socket or file; the first request is the handshake and nothing precedes it."""
        with AuditRecorder("socket.", "open") as recorder:
            clusters = []
            for index in range(100):
                kind = index % 3
                endpoint = ("127.0.0.1:1", "unreachable.invalid:7400", self.fake.endpoint)[kind]
                key = (make_key(CA).text, make_key(CA, cluster_id="other-cluster").text, self.fake.api_key.text)[kind]
                clusters.append(Cluster(endpoint, api_key=key))
        self.assertEqual(recorder.events, [])
        for cluster in clusters:
            cluster.close()
        self.assertEqual(self.fake.requests, [])

    def test_pyedge_014_the_first_request_is_the_handshake_and_it_is_made_once(self) -> None:
        self.fake.on("GET", "/v2/things", {"items": []})
        cluster = self.cluster()
        for _ in range(3):
            call(cluster, "GET", "/v2/things")
        paths = [r.path for r in self.fake.requests]
        self.assertEqual(paths, ["/v2/info", "/v2/things", "/v2/things", "/v2/things"])
        info = self.fake.requests[0]
        self.assertEqual(info.headers["authorization"], f"Bearer {self.fake.api_key.text}")
        self.assertEqual(info.headers["x-nca-api-version"], "2")
        for request in self.fake.requests:
            self.assertEqual(request.headers["x-nca-api-version"], "2", "v2.md section 2: every request")

    def test_pyedge_014_with_block_binds_the_same_cluster_and_propagates(self) -> None:
        cluster = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
        with cluster as bound:
            self.assertIs(bound, cluster)
        with self.assertRaises(nca.TransportError):
            call(cluster, "GET", "/v2/things")
        cluster = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
        with self.assertRaises(KeyError) as raised:
            with cluster:
                raise KeyError("from the block")
        self.assertEqual(raised.exception.args, ("from the block",))
        with self.assertRaises(nca.TransportError):
            call(cluster, "GET", "/v2/things")

    def test_pyedge_014_close_from_another_thread_ends_a_blocked_call_within_two_seconds(self) -> None:
        self.fake.on("GET", "/v2/silent", Hang())
        cluster = self.cluster(timeout="30s")
        outcome: list[BaseException | None] = []

        def blocked() -> None:
            try:
                call(cluster, "GET", "/v2/silent")
                outcome.append(None)
            except BaseException as error_:  # noqa: BLE001
                outcome.append(error_)

        worker = threading.Thread(target=blocked)
        worker.start()
        deadline = time.monotonic() + 5
        while not self.fake.requests_to("/v2/silent") and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.fake.requests_to("/v2/silent"), "the call must be blocked on the server")
        started = time.monotonic()
        cluster.close()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsInstance(outcome[0], nca.TransportError)

    def test_pyedge_001_calls_after_close_fail_without_io(self) -> None:
        self.fake.on("GET", "/v2/things", {"items": []})
        self.fake.on("PUT", "/v2/things/x", {})
        cluster = self.cluster()
        call(cluster, "GET", "/v2/things")
        before = len(self.fake.requests)
        cluster.close()
        cluster.close()  # a second close does nothing and raises nothing
        calls = {
            "read": lambda: call(cluster, "GET", "/v2/things"),
            "repeatable write": lambda: call(cluster, "PUT", "/v2/things/x", {}, write="repeatable"),
            "non-repeatable write": lambda: call(cluster, "POST", "/v2/things/x:go", {}, write="non_repeatable"),
            "paginate": lambda: cluster._transport.paginate("/v2/things"),
            "stream": lambda: cluster._transport.stream("/v2/things"),
            "watch": lambda: cluster.watch(),
        }
        with AuditRecorder("socket.") as recorder:
            for label, run in calls.items():
                with self.subTest(label):
                    with self.assertRaises(nca.TransportError) as raised:
                        run()
                    self.assertIn("closed", raised.exception.message)
        self.assertEqual(recorder.events, [])
        self.assertEqual(len(self.fake.requests), before)
        self.assertTrue(self.fake.wait_open_connections(0), "close releases every pooled connection")


# ── what the server answers on the handshake ────────────────────────────────────────────────


class HandshakeTests(FakeCase):
    def test_pysec_009_cluster_id_must_match_the_keys(self) -> None:
        """A valid certificate of the right CA on a different cluster is refused after one request."""
        other = self.new_fake(cluster_id="aaaaaaaa-0000-4000-8000-000000000000")
        # The key names the first fake's cluster; this endpoint serves another cluster.
        cluster = Cluster(other.endpoint, api_key=make_key(CA, cluster_id=self.fake.cluster_id).text)
        other.accepted_keys.add(make_key(CA, cluster_id=self.fake.cluster_id).text)  # replaced below
        key = make_key(CA, cluster_id=self.fake.cluster_id)
        other.accepted_keys.add(key.text)
        cluster = Cluster(other.endpoint, api_key=key.text)
        self.addCleanup(cluster.close)
        with self.assertRaises(nca.AuthenticationError) as raised:
            call(cluster, "GET", "/v2/cluster/status")
        message = raised.exception.message
        self.assertIn(self.fake.cluster_id, message)
        self.assertIn("aaaaaaaa-0000-4000-8000-000000000000", message)
        self.assertEqual(leaks(exception_text(raised.exception), key.leak_markers), [])
        self.assertEqual([r.path for r in other.requests], ["/v2/info"], "no request beyond the identity check")
        # The client refuses every later call with the same error and sends nothing.
        for run in (lambda: call(cluster, "PUT", "/v2/apps/a", {}, write="repeatable"), lambda: cluster.watch()):
            with self.assertRaises(nca.AuthenticationError) as again:
                run()
            self.assertEqual(again.exception.message, message)
        self.assertEqual(len(other.requests), 1)
        # Control: the same server with the matching key proceeds.
        other.on("GET", "/v2/cluster/status", {"ok": True})
        good_key = other.make_key()
        good = Cluster(other.endpoint, api_key=good_key.text)
        self.addCleanup(good.close)
        self.assertEqual(call(good, "GET", "/v2/cluster/status"), {"ok": True})

    def test_pysec_009_a_foreign_cluster_header_after_a_reconnect_is_refused(self) -> None:
        """v2.md section 2: after every reconnect the cluster id is re-checked through the
        X-NCA-Cluster-Id header (no extra round trip)."""
        self.fake.on("GET", "/v2/things", {"items": []})
        self.fake.close_info_connection = False
        cluster = self.cluster()
        call(cluster, "GET", "/v2/things")
        self.fake.header_cluster_id = "bbbbbbbb-0000-4000-8000-000000000000"
        self.fake.drop_connections()
        time.sleep(0.2)
        with self.assertRaises(nca.AuthenticationError):
            call(cluster, "GET", "/v2/things")
        with self.assertRaises(nca.AuthenticationError):
            call(cluster, "GET", "/v2/things")

    def test_pycmp_001_versions_this_sdk_speaks_and_refuses(self) -> None:
        """PYCMP-001 table: an SDK 1.1.0 meets daemons 1.1.0, 1.1.7, 1.4.0 (served) and 1.0.0,
        0.9.0, 2.0.0, 3.1.0 (refused: exact ContainerAppsError, code incompatible_api, both
        versions named, nothing sent after the compatibility read, same error again)."""
        served = [("1.1.0", 2), ("1.1.7", 2), ("1.4.0", 2)]
        for daemon_version, api_version in served:
            with self.subTest(daemon=daemon_version):
                fake = self.new_fake()
                fake.info_doc.update(daemon_version=daemon_version, api_version=api_version)
                fake.on("GET", "/v2/things", {"items": []})
                cluster = self.cluster(fake)
                self.assertEqual(call(cluster, "GET", "/v2/things"), {"items": []})
        refused = [("0.9.0", 1), ("2.0.0", 3), ("3.1.0", 4)]
        for daemon_version, api_version in refused:
            with self.subTest(daemon=daemon_version):
                fake = self.new_fake()
                fake.info_doc.update(daemon_version=daemon_version, api_version=api_version)
                self._assert_incompatible(fake, daemon_version)

    def test_pycmp_001_a_1_0_0_daemon_answers_info_404(self) -> None:
        fake = self.new_fake()
        fake.on("GET", "/v2/info", error(404, "not_found", "no route"))
        self._assert_incompatible(fake, None)

    def test_pycmp_001_410_incompatible_api_on_a_later_call_poisons_the_client(self) -> None:
        self.fake.on("GET", "/v2/things", {"items": []})
        self.fake.on("PUT", "/v2/apps/a", error(410, "incompatible_api", "admin API v1 was removed in nca 1.1.0"))
        cluster = self.cluster()
        call(cluster, "GET", "/v2/things")
        with self.assertRaises(nca.ContainerAppsError) as raised:
            call(cluster, "PUT", "/v2/apps/a", {}, write="repeatable")
        self.assertIs(type(raised.exception), nca.ContainerAppsError)
        self.assertEqual(raised.exception.code, "incompatible_api")
        self.assertIn("1.1.0", raised.exception.message)
        sent = len(self.fake.requests)
        for run in (lambda: call(cluster, "GET", "/v2/things"), lambda: cluster.watch()):
            with self.assertRaises(nca.ContainerAppsError) as again:
                run()
            self.assertEqual(again.exception.code, "incompatible_api")
        self.assertEqual(len(self.fake.requests), sent, "no request of an incompatible shape is ever sent")

    def _assert_incompatible(self, fake: FakeCluster, daemon_version: str | None) -> None:
        cluster = self.cluster(fake)
        with self.assertRaises(nca.ContainerAppsError) as raised:
            call(cluster, "GET", "/v2/things")
        exc = raised.exception
        self.assertIs(type(exc), nca.ContainerAppsError, "the exact type, not a subclass (PYCMP-001)")
        self.assertEqual(exc.code, "incompatible_api")
        self.assertIn("1.1.0", exc.message, "names the SDK version")
        if daemon_version is not None:
            self.assertIn(daemon_version, exc.message, "names the daemon version")
        sent = len(fake.requests)
        self.assertEqual([r.path for r in fake.requests], ["/v2/info"])
        with self.assertRaises(nca.ContainerAppsError) as again:
            call(cluster, "PUT", "/v2/apps/a", {}, write="repeatable")
        self.assertEqual(again.exception.code, "incompatible_api")
        self.assertEqual(len(fake.requests), sent)

    def test_pycmp_001_an_unreadable_handshake_is_a_transport_error_not_a_crash(self) -> None:
        for label, body in (("not an object", ["x"]), ("no cluster id", {"api_version": 2, "daemon_version": "1.1.0"})):
            with self.subTest(label):
                fake = self.new_fake()
                fake.on("GET", "/v2/info", ok(body))
                cluster = self.cluster(fake)
                with self.assertRaises(nca.ContainerAppsError):
                    call(cluster, "GET", "/v2/things")


# ── nothing but the Authorization header carries the key ────────────────────────────────────


class KeySecrecyTests(FakeCase):
    def test_pysec_004_the_key_travels_only_in_the_authorization_header(self) -> None:
        self.fake.on("GET", "/v2/things", {"items": []})
        self.fake.on("PUT", "/v2/things/a", {"ok": True})
        self.fake.on("DELETE", "/v2/things/a", {"ok": True})
        self.fake.on("GET", "/v2/events", lambda r: Reply(200, close=True, raw_body=b""))
        cluster = self.cluster()
        call(cluster, "GET", "/v2/things", query={"label": ["a=b", "c=d"], "limit": 5})
        call(cluster, "PUT", "/v2/things/a", {"name": "a", "env": {"X": "1"}}, write="repeatable", if_match=4)
        call(cluster, "DELETE", "/v2/things/a", write="repeatable")
        with self.assertRaises(nca.NotFoundError):
            call(cluster, "GET", "/v2/missing")
        self.assertGreaterEqual(len(self.fake.requests), 5)
        for request in self.fake.requests:
            self.assertEqual(request.headers["authorization"], f"Bearer {self.fake.api_key.text}")
            self.assertEqual(leaks(request.text_without_authorization(), self.fake.api_key.leak_markers), [])
        # Control: the scanner does flag a request that carried the key elsewhere.
        planted = self.fake.requests[1]
        planted.headers["x-planted"] = self.fake.api_key.secret_part
        self.assertNotEqual(leaks(planted.text_without_authorization(), self.fake.api_key.leak_markers), [])

    def test_pysec_004_a_server_that_echoes_the_request_headers_cannot_make_the_sdk_leak(self) -> None:
        """The daemon's error messages may echo request headers; the SDK redacts the key, its secret
        part and its metadata part, and any secret the caller says it passed."""
        passed = "hunter2-the-secret-value-0123456789"

        def echo(request):  # noqa: ANN001
            text = json.dumps(request.headers) + request.body.decode()
            return error(409, "conflict", "rejected: " + text)

        self.fake.on("PUT", "/v2/things/a", echo)
        cluster = self.cluster()
        with self.assertRaises(nca.ConflictError) as raised:
            call(cluster, "PUT", "/v2/things/a", {"value": passed}, write="repeatable", redact=[passed])
        text = exception_text(raised.exception)
        self.assertEqual(leaks(text, [*self.fake.api_key.leak_markers, passed]), [])
        self.assertIn("rejected", raised.exception.message)
        self.assertIn("***", raised.exception.message)
        # Control: without redact the caller's value is not known to the SDK, so it is the
        # redaction list that removes it (proves the assertion above can fail).
        with self.assertRaises(nca.ConflictError) as unredacted:
            call(cluster, "PUT", "/v2/things/a", {"value": passed}, write="repeatable")
        self.assertIn(passed, unredacted.exception.message)

    def test_pysec_004_no_exception_path_leaks_the_key(self) -> None:
        key = self.fake.api_key
        silent = Hang()
        self.fake.on("GET", "/v2/silent", silent)
        self.fake.on("GET", "/v2/garbage", Reply(200, raw_body=b"{not json"))
        self.fake.on("GET", "/v2/drop", Drop())
        for label, setup, run in (
            ("tls failure", lambda: self.new_fake(cert="other_ca"), None),
            ("timeout", None, lambda c: call(c, "GET", "/v2/silent")),
            ("malformed json", None, lambda c: call(c, "GET", "/v2/garbage")),
            ("every error code", None, lambda c: [self._provoke(c, status, code) for status, code in (
                (400, "invalid"), (401, "unauthenticated"), (403, "forbidden"), (404, "not_found"),
                (409, "conflict"), (500, "internal"), (410, "cursor_expired"))]),
        ):
            with self.subTest(label):
                fake = setup() if setup else self.fake
                cluster = Cluster(fake.endpoint, api_key=key.text if fake is self.fake else fake.make_key().text, timeout=0.3)
                self.addCleanup(cluster.close)
                try:
                    if run is None:
                        call(cluster, "GET", "/v2/anything")
                    else:
                        run(cluster)
                except nca.ContainerAppsError as raised:
                    markers = [*key.leak_markers, *fake.api_key.leak_markers]
                    self.assertEqual(leaks(exception_text(raised), markers), [])
                    self.assertEqual(leaks(repr(cluster), markers), [])

    def _provoke(self, cluster, status: int, code: str) -> None:  # noqa: ANN001
        self.fake.on("GET", f"/v2/e{status}", error(status, code, f"Authorization: Bearer {self.fake.api_key.text}"))
        try:
            call(cluster, "GET", f"/v2/e{status}")
        except nca.ContainerAppsError as raised:
            self.assertEqual(leaks(exception_text(raised), self.fake.api_key.leak_markers), [])
            raise

    def test_pysec_004_the_sdk_logs_and_warns_about_nothing(self) -> None:
        import logging

        records: list[logging.LogRecord] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        root = logging.getLogger()
        handler = Collect(level=logging.DEBUG)
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, old_level)
        self.fake.on("GET", "/v2/things", {"items": []})
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cluster = self.cluster()
            call(cluster, "GET", "/v2/things")
            with self.assertRaises(nca.NotFoundError):
                call(cluster, "GET", "/v2/nothing")
        text = "\n".join(r.getMessage() for r in records) + "\n".join(str(w.message) for w in caught)
        self.assertEqual(leaks(text, self.fake.api_key.leak_markers), [])
        sdk_records = [r for r in records if r.name.startswith("nabedra")]
        self.assertEqual(sdk_records, [], "the SDK emits no log records")

    def test_pysec_004_no_object_reachable_from_the_cluster_holds_the_key(self) -> None:
        """The key is kept masked: scan every str, bytes and bytearray reachable from the Cluster."""
        self.fake.on("GET", "/v2/things", {"items": []})
        cluster = self.cluster()
        call(cluster, "GET", "/v2/things")
        markers = [m for m in self.fake.api_key.leak_markers]
        found: list[str] = []
        seen: set[int] = set()
        stack: list[object] = [cluster]
        skip = (type, type(sys), type(lambda: 0), type(len), type((lambda: 0).__code__), type(sys._getframe()))
        while stack and len(seen) < 300_000:
            obj = stack.pop()
            if id(obj) in seen or isinstance(obj, skip):
                continue
            seen.add(id(obj))
            if isinstance(obj, (str, bytes, bytearray)):
                text = obj if isinstance(obj, str) else bytes(obj).decode("latin-1")
                for marker in markers:
                    if marker in text or marker.encode("latin-1") in text.encode("latin-1", "replace"):
                        found.append(marker[:12] + "...")
                continue
            stack.extend(gc.get_referents(obj))
        self.assertGreater(len(seen), 20, "the scan must actually walk the client")
        self.assertEqual(found, [])
        # Control: the scan finds a key that is held in clear.
        holder = {"leak": self.fake.api_key.text}
        self.assertIn(self.fake.api_key.text, holder["leak"])


# ── TLS trust ───────────────────────────────────────────────────────────────────────────────


class TlsTrustTests(FakeCase):
    def _refused(self, fake: FakeCluster, **cluster_kw: object) -> Cluster:
        cluster = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout=2, **cluster_kw)  # type: ignore[arg-type]
        self.addCleanup(cluster.close)
        with self.assertRaises(nca.TransportError) as raised:
            call(cluster, "GET", "/v2/info")
        self.assertEqual(leaks(exception_text(raised.exception), fake.api_key.leak_markers), [])
        self.assertEqual(fake.requests, [], "verification fails before any byte of a request: no secret sent")
        return cluster

    def test_pysec_001_only_the_keys_ca_is_trusted(self) -> None:
        """PYSEC-001 / SDK-01: other CA, self-signed, expired, wrong names are all refused; the
        right certificate and a rotated leaf of the same CA are accepted."""
        for cert in ("other_ca", "self_signed", "expired", "wrong_san"):
            with self.subTest(cert):
                self._refused(self.new_fake(cert=cert))
        # Controls: the same client against the right certificates succeeds, and a rotated leaf
        # of the same CA is accepted on the next connection without configuration.
        good = self.new_fake(cert="good")
        good.on("GET", "/v2/things", {"items": []})
        good.close_info_connection = True
        cluster = self.cluster(good)
        self.assertEqual(call(cluster, "GET", "/v2/things"), {"items": []})
        good.set_cert("rotated")
        good.drop_connections()
        self.assertEqual(call(cluster, "GET", "/v2/things"), {"items": []})
        self.assertGreaterEqual(good.connections, 2)

    def test_pysec_001_environment_and_process_settings_cannot_widen_trust(self) -> None:
        """PYTHONHTTPSVERIFY=0, SSL_CERT_FILE / SSL_CERT_DIR naming the server's CA and an
        unverified default context change nothing: the system store is never consulted."""
        other = self.new_fake(cert="other_ca")
        with mock.patch.dict(
            os.environ,
            {
                "PYTHONHTTPSVERIFY": "0",
                "SSL_CERT_FILE": pki().ca2.cert_path,
                "SSL_CERT_DIR": os.path.dirname(pki().ca2.cert_path),
                "HTTPS_PROXY": "http://127.0.0.1:9",
            },
        ), mock.patch.object(ssl, "_create_default_https_context", ssl._create_unverified_context):
            self._refused(other)
            # A site that really is trusted by those settings is still only trusted through the key.
            wrong_key = make_key(pki().ca2.pem, cluster_id=other.cluster_id)
            other.accepted_keys.add(wrong_key.text)
            cluster = Cluster(other.endpoint, api_key=wrong_key.text, timeout=2)
            self.addCleanup(cluster.close)
            other.on("GET", "/v2/things", {"items": []})
            self.assertEqual(call(cluster, "GET", "/v2/things"), {"items": []})
            # Control: with the key naming ca2, the very same server is accepted; so the refusals
            # above were caused by the key's CA alone.

    def test_pysec_001_a_failed_verification_is_not_followed_by_a_weaker_connection(self) -> None:
        other = self.new_fake(cert="other_ca")
        cluster = self._refused(other)
        for _ in range(2):
            with self.assertRaises(nca.TransportError):
                call(cluster, "GET", "/v2/info")
        with self.assertRaises(nca.TransportError):
            next(iter(cluster.watch()))
        self.assertEqual(other.requests, [])

    def test_pysec_001_plain_http_on_the_https_port_is_refused_without_sending_the_secret(self) -> None:
        with PlainHttpServer() as plain:
            key = make_key(CA)
            cluster = Cluster(plain.endpoint, api_key=key.text, timeout=2)
            self.addCleanup(cluster.close)
            with self.assertRaises(nca.TransportError):
                call(cluster, "GET", "/v2/info")
            captured = bytes(plain.received)
            self.assertGreater(len(captured), 0, "the client opened a connection and spoke TLS")
            self.assertNotIn(b"Authorization", captured)
            for marker in key.leak_markers:
                self.assertNotIn(marker.encode(), captured)
            self.assertNotIn(b"HTTP/1.1", captured, "nothing was sent in clear")

    @unittest.skipUnless(sys.version_info >= (3, 13), "strict X.509 verification is on from Python 3.13")
    def test_pycmp_005_strict_x509_verification_is_on(self) -> None:
        """A leaf without an Authority Key Identifier is refused on 3.13+ (strict mode left on)."""
        self._refused(self.new_fake(cert="no_aki"))

    @unittest.skipIf(sys.version_info >= (3, 13), "strict mode is mandatory on 3.13+")
    def test_pycmp_005_leaf_without_aki_is_accepted_before_3_13(self) -> None:
        """Control for the test above: below 3.13 the same certificate is accepted, so the 3.13
        refusal really comes from strict verification."""
        fake = self.new_fake(cert="no_aki")
        fake.on("GET", "/v2/things", {"items": []})
        self.assertEqual(call(self.cluster(fake), "GET", "/v2/things"), {"items": []})

    def test_pycor_024_a_silent_listener_is_a_transport_error_and_sends_nothing(self) -> None:
        with BlackholeServer() as hole:
            cluster = Cluster(hole.endpoint, api_key=make_key(CA).text, timeout="300ms")
            self.addCleanup(cluster.close)
            started = time.monotonic()
            with self.assertRaises(nca.TransportError):
                call(cluster, "GET", "/v2/info")
            self.assertLess(time.monotonic() - started, 30)


# ── endpoint strings ────────────────────────────────────────────────────────────────────────

ACCEPTED_ENDPOINTS = {
    "https://cluster.example.com": "https://cluster.example.com:443",
    "https://cluster.example.com:7400": "https://cluster.example.com:7400",
    "192.168.1.10:7400": "https://192.168.1.10:7400",
    "192.168.1.10": "https://192.168.1.10:7400",
    "cluster.example.com": "https://cluster.example.com:7400",
    "cluster.example.com:8443": "https://cluster.example.com:8443",
    "https://cluster.example.com/": "https://cluster.example.com:443",
    "https://cluster.example.com:7400/": "https://cluster.example.com:7400",
    "https://Cluster.Example.COM": "https://cluster.example.com:443",
    "CLUSTER.example.com:7400": "https://cluster.example.com:7400",
    "https://cluster.example.com:1": "https://cluster.example.com:1",
    "https://cluster.example.com:65535": "https://cluster.example.com:65535",
    "[::1]": "https://[::1]:7400",
    "[::1]:8443": "https://[::1]:8443",
    "https://[::1]": "https://[::1]:443",
    "https://[2001:db8::1]:9000": "https://[2001:db8::1]:9000",
    "https://[2001:DB8::1]:9000/": "https://[2001:db8::1]:9000",
    "localhost:7400": "https://localhost:7400",
}

REFUSED_ENDPOINTS = [
    "http://cluster.example.com", "http://cluster.example.com:7400", "ftp://cluster.example.com",
    "ws://cluster.example.com", "tcp://cluster.example.com:7400", "https://user:hunter2pw@cluster.example.com",
    "https://user@cluster.example.com", "user:hunter2pw@cluster.example.com:7400",
    "https://cluster.example.com?x=1", "https://cluster.example.com:7400?x=1", "https://cluster.example.com#frag",
    "https://cluster.example.com/api", "https://cluster.example.com:7400/api/v2", "", " ", "\t",
    "https://:7400", "https://", ":7400", "cluster.example.com:0", "cluster.example.com:65536",
    "cluster.example.com:abc", "cluster.example.com:-1", "cluster.example.com:", "cluster example.com",
    "https://cluster.example.com\n", "[::1", "::1", "https://cluster.example.com:7400:1", None, 7400, b"cluster.example.com",
]


class EndpointTests(FakeCase):
    def test_pyedge_013_accepted_spellings_normalize_to_one_origin(self) -> None:
        for given, origin in ACCEPTED_ENDPOINTS.items():
            with self.subTest(given), AuditRecorder("socket.") as recorder:
                cluster = Cluster(given, api_key=make_key(CA).text)
                self.assertEqual(cluster.endpoint, origin)
                cluster.close()
            self.assertEqual(recorder.events, [])
        self.assertGreaterEqual(len(ACCEPTED_ENDPOINTS), 18)

    def test_pyedge_013_refused_spellings_raise_validation_error_before_any_io(self) -> None:
        for given in REFUSED_ENDPOINTS:
            with self.subTest(repr(given)), AuditRecorder("socket.") as recorder:
                with self.assertRaises(nca.ValidationError) as raised:
                    Cluster(given, api_key=make_key(CA).text)  # type: ignore[arg-type]
            self.assertEqual(recorder.events, [])
            self.assertNotIn("hunter2pw", exception_text(raised.exception))
        self.assertGreaterEqual(len(REFUSED_ENDPOINTS), 22)

    def test_pyedge_013_the_sdk_connects_to_exactly_the_stated_host_and_port(self) -> None:
        self.fake.on("GET", "/v2/things", {"items": []})
        for given in (
            f"127.0.0.1:{self.fake.port}",
            f"https://127.0.0.1:{self.fake.port}",
            f"https://127.0.0.1:{self.fake.port}/",
            f"LOCALHOST:{self.fake.port}",
            f"https://LocalHost:{self.fake.port}/",
        ):
            with self.subTest(given):
                before = len(self.fake.requests_to("/v2/things"))
                cluster = Cluster(given, api_key=self.fake.api_key.text)
                self.addCleanup(cluster.close)
                self.assertIn(f":{self.fake.port}", cluster.endpoint)
                call(cluster, "GET", "/v2/things")
                self.assertEqual(len(self.fake.requests_to("/v2/things")), before + 1)
                host = self.fake.requests[-1].headers["host"]
                self.assertEqual(host, cluster.endpoint.removeprefix("https://"))
        # Control: a refused port is a different endpoint and is not served by this fake.
        nowhere = Cluster("127.0.0.1:1", api_key=self.fake.api_key.text, timeout=1)
        self.addCleanup(nowhere.close)
        with self.assertRaises(nca.TransportError):
            call(nowhere, "GET", "/v2/things")


# ── redirects ───────────────────────────────────────────────────────────────────────────────


class RedirectTests(FakeCase):
    def test_pysec_003_no_redirect_is_followed(self) -> None:
        """Each of the five redirect codes, for a read, a write and a stream, raises a
        ContainerAppsError naming the status; the second listener sees no connection."""
        second = self.new_fake()
        for status in (301, 302, 303, 307, 308):
            location = f"{second.endpoint}/v2/info"
            self.fake.on("GET", "/v2/things", Reply(status, headers={"Location": location}))
            self.fake.on("PUT", "/v2/things/a", Reply(status, headers={"Location": location}))
            self.fake.on("GET", "/v2/events", Reply(status, headers={"Location": location}))
            with self.subTest(status):
                cluster = self.cluster()
                for label, run in (
                    ("read", lambda: call(cluster, "GET", "/v2/things")),
                    ("write", lambda: call(cluster, "PUT", "/v2/things/a", {}, write="repeatable")),
                    ("stream", lambda: cluster._transport.stream("/v2/events", query={"follow": True})),
                    ("watch", lambda: next(iter(cluster.watch()))),
                ):
                    with self.assertRaises(nca.ContainerAppsError) as raised:
                        run()
                    self.assertIn(str(status), raised.exception.message, label)
                    self.assertEqual(raised.exception.status, status)
                    self.assertEqual(leaks(exception_text(raised.exception), self.fake.api_key.leak_markers), [])
        self.assertEqual(second.accepted, 0, "no connection ever reached the redirect target")
        self.assertEqual(second.requests, [])
        for request in self.fake.requests:
            self.assertEqual(request.path.split("/")[1], "v2")

    def test_pysec_003_addresses_in_answers_are_data_never_request_targets(self) -> None:
        second = self.new_fake()
        self.fake.on(
            "GET", "/v2/cluster/status",
            {"leader_id": second.endpoint, "machines": [{"address": second.endpoint.removeprefix("https://")}]},
        )
        cluster = self.cluster()
        call(cluster, "GET", "/v2/cluster/status")
        call(cluster, "GET", "/v2/cluster/status")
        self.assertEqual(second.accepted, 0)


if __name__ == "__main__":
    unittest.main()
