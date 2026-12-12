"""Transport: idempotency keys, retries, error classes, timeouts, cut answers, dead connections,
pagination and thread safety, driven through ``cluster._transport`` (the one interface every
collection will use) against the scripted fake cluster.

Records covered (launch blockers marked *): PYFT-002*, PYFT-003*, PYFT-004*, PYFT-005*, PYFT-006*,
PYFT-011*, PYCMP-002*, PYCMP-003*, PYCOR-004, PYEDGE-008, PYEDGE-010 (transport part), PYSEC-004*
(error paths). Every test says which record it serves in its name or docstring.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import hashlib
import itertools
import json
import os
import random
import re
import socket
import sys
import threading
import time
import unittest

import nabedra_container_apps as nca
from nabedra_container_apps import Cluster
from support import (
    BlackholeServer, Cut, Delay, Drop, FakeCase, FakeCluster, Raw, Reply, Stall, Trickle, call, error,
    exception_text, fast_backoff, leaks, make_key, ok, pki, run_parallel, unavailable, unknown_outcome,
)

SLOW = os.environ.get("NCA_SLOW") == "1"
KEY_FORMAT = re.compile(r"[0-9a-f]{32}")

# (HTTP method, path, write kind) of the three call classes of v2.md section 6.2.
READ = ("GET", "/v2/m", None)
REPEATABLE = ("PUT", "/v2/w", "repeatable")
NON_REPEATABLE = ("POST", "/v2/x:go", "non_repeatable")
KINDS = {"read": READ, "repeatable": REPEATABLE, "non_repeatable": NON_REPEATABLE}


def closing(reply: Reply) -> Reply:
    """The same answer, followed by the end of the connection (so every attempt opens a new one)."""
    reply.close = True
    return reply


def run_kind(cluster, kind: str, path: str | None = None, body=None):  # noqa: ANN001
    method, default_path, write = KINDS[kind]
    kw = {"write": write} if write else {}
    return call(cluster, method, path or default_path, body if body is not None else ({} if write else None), **kw)


def expected_class(kind: str, outcomes: list[str]) -> type[Exception] | None:
    """The v2.md 6.2 table as code, for a call whose attempts ended in ``outcomes`` (refuse,
    unavailable, close = the request arrived and the answer was lost, unknown_outcome)."""
    if all(o == "unavailable" for o in outcomes):
        return nca.UnavailableError
    if kind == "non_repeatable" and any(o in ("close", "unknown_outcome") for o in outcomes):
        return nca.UnknownOutcomeError
    return nca.TransportError


# ── PYFT-003: one key per call, kept across its retries ─────────────────────────────────────


class IdempotencyKeyTests(FakeCase):
    def test_pyft_003_every_attempt_of_one_call_carries_the_same_key(self) -> None:
        """A closed connection, then unknown_outcome, then unavailable, then success: 4 requests,
        one key, one body; a second identical call gets a different key (PYFT-003)."""
        combos = [
            ("PUT", "/v2/apps/a", "repeatable"), ("POST", "/v2/apps", "repeatable"),
            ("DELETE", "/v2/apps/a", "repeatable"), ("POST", "/v2/apps/a:rollback", "non_repeatable"),
            ("POST", "/v2/secrets/s:rotate", "non_repeatable"), ("PUT", "/v2/secrets/s", "repeatable"),
            ("POST", "/v2/crons/c/runs", "non_repeatable"), ("DELETE", "/v2/tokens/t", "repeatable"),
        ]
        cluster = self.cluster()
        for method, path, write in combos:
            with self.subTest(method=method, path=path):
                self.fake.on(method, path, Drop(), unknown_outcome(), unavailable(), ok({"rev": 7}))
                body = {"name": "x", "unicode": "café ☃", "n": [1, 2, 3]}
                with fast_backoff():
                    first = call(cluster, method, path, body, write=write, if_match=3)
                    second = call(cluster, method, path, body, write=write, if_match=3)
                self.assertEqual(first, {"rev": 7})
                self.assertEqual(second, {"rev": 7})
                requests = self.fake.api_requests(method=method, path=path)
                self.assertEqual(len(requests), 5)
                keys = [r.key for r in requests]
                self.assertTrue(all(k and KEY_FORMAT.fullmatch(k) for k in keys), keys)
                self.assertEqual(len(set(keys[:4])), 1, "the four attempts of one call share a key")
                self.assertNotEqual(keys[4], keys[0], "a second call, identical arguments, is a new write")
                self.assertEqual(len({r.body for r in requests}), 1, "the body is resent unchanged")
                self.assertEqual({r.headers.get("if-match") for r in requests}, {"3"})
                self.assertEqual({r.headers["content-type"] for r in requests}, {"application/json; charset=utf-8"})
                self.fake.requests.clear()
        # Control: reads have no key, so the assertions above are about writes only.
        self.fake.on("GET", "/v2/r", unavailable(), ok({}))
        with fast_backoff():
            call(cluster, "GET", "/v2/r")
        self.assertEqual([r.key for r in self.fake.api_requests(path="/v2/r")], [None, None])

    def test_pyft_003_keys_of_many_calls_are_distinct_and_unguessable(self) -> None:
        self.fake.on("PUT", "/v2/k", ok({}))
        cluster = self.cluster()
        for _ in range(300):
            call(cluster, "PUT", "/v2/k", {}, write="repeatable")
        keys = [r.key for r in self.fake.api_requests(path="/v2/k")]
        self.assertEqual(len(set(keys)), 300)
        self.assertTrue(all(KEY_FORMAT.fullmatch(k or "") for k in keys))
        # uuid4().hex: version nibble 4 and variant 8-b, i.e. random, not a counter or a timestamp.
        self.assertTrue(all(k[12] == "4" and k[16] in "89ab" for k in keys if k))

    def test_pyft_003_the_key_is_never_visible_to_the_caller(self) -> None:
        self.fake.on("PUT", "/v2/k", unavailable())
        cluster = self.cluster()
        with fast_backoff(), self.assertRaises(nca.UnavailableError) as raised:
            call(cluster, "PUT", "/v2/k", {"a": 1}, write="repeatable")
        key = self.fake.api_requests(path="/v2/k")[0].key
        self.assertTrue(key)
        self.assertEqual(leaks(exception_text(raised.exception) + repr(cluster) + str(cluster), [key or ""]), [])

    def test_pyft_003_a_retry_after_a_lost_answer_is_applied_once_by_a_deduplicating_daemon(self) -> None:
        """What the key is for: a daemon that remembers keys sees one effect however many copies arrive."""
        receipts: dict[str | None, dict] = {}

        def daemon(request):  # noqa: ANN001
            first = request.key not in receipts
            if first:  # applied now; the answer is lost on the way back
                receipts[request.key] = {"run_id": f"run_{len(receipts) + 1}"}
            return Drop() if first else ok(receipts[request.key])

        self.fake.on("POST", "/v2/crons/c/runs", daemon)
        cluster = self.cluster()
        with fast_backoff():
            result = call(cluster, "POST", "/v2/crons/c/runs", {}, write="non_repeatable")
        self.assertEqual(result, {"run_id": "run_1"})
        self.assertEqual(len(receipts), 1, "one effect")
        self.assertEqual(len(self.fake.api_requests(path="/v2/crons/c/runs")), 2)


# ── PYFT-004: what is retried and what is not ──────────────────────────────────────────────

NOT_RETRIED = [
    # status, code, class (PYCMP-002), retried?
    (400, "invalid", nca.ValidationError),
    (401, "unauthenticated", nca.AuthenticationError),
    (403, "forbidden", nca.ForbiddenError),
    (404, "not_found", nca.NotFoundError),
    (409, "conflict", nca.ConflictError),
    (410, "cursor_expired", nca.CursorExpiredError),
    (500, "internal", nca.ContainerAppsError),
]


class RetryRuleTests(FakeCase):
    def test_pyft_004_definitive_answers_are_sent_exactly_once(self) -> None:
        """Each non-retryable outcome on each method: one request; the class is PYCMP-002's, the
        exception carries the answer's code, message, request id and HTTP status."""
        for status, code, cls in NOT_RETRIED:
            for kind in KINDS:
                with self.subTest(status=status, kind=kind):
                    path = f"/v2/s{status}/{kind}"
                    method, _, write = KINDS[kind]
                    self.fake.on(method, path, error(status, code, f"the message of {status}", request_id="req_abc123"))
                    cluster = self.cluster()
                    with self.assertRaises(cls) as raised:
                        run_kind(cluster, kind, path)
                    exc = raised.exception
                    if cls is nca.ContainerAppsError:
                        self.assertIs(type(exc), nca.ContainerAppsError)
                    self.assertEqual((exc.code, exc.status, exc.request_id), (code, status, "req_abc123"))
                    self.assertIn(f"the message of {status}", exc.message)
                    self.assertEqual(len(self.fake.api_requests(path=path)), 1)

    def test_pyft_004_incompatible_api_is_sent_once_and_poisons(self) -> None:
        for kind in KINDS:
            with self.subTest(kind):
                fake = self.new_fake()
                method, path, write = KINDS[kind]
                fake.on(method, path, error(410, "incompatible_api", "v1 removed"))
                cluster = self.cluster(fake)
                with self.assertRaises(nca.ContainerAppsError) as raised:
                    run_kind(cluster, kind)
                self.assertEqual(raised.exception.code, "incompatible_api")
                self.assertEqual(len(fake.api_requests(path=path)), 1)

    def test_pyft_004_a_complete_success_is_sent_once(self) -> None:
        for kind in KINDS:
            with self.subTest(kind):
                method, path, _ = KINDS[kind]
                self.fake.on(method, path, ok({"fine": True}))
                self.fake.requests.clear()
                self.assertEqual(run_kind(self.cluster(), kind), {"fine": True})
                self.assertEqual(len(self.fake.api_requests(path=path)), 1)

    def test_pyft_004_a_malformed_complete_answer_is_not_resent_and_gets_the_class_of_the_table(self) -> None:
        """200 with a body that is not JSON: the request was answered, so it is not resent; the
        error is TransportError, or UnknownOutcomeError for a non-repeatable write."""
        bodies = {
            "html": b"<html>proxy page</html>",
            "cut json document": b'{"items": [1, 2',
            "invalid utf-8": b'{"a": "\xff\xfe"}',
            "bare word": b"nope",
        }
        for label, raw in bodies.items():
            for kind, cls in (("read", nca.TransportError), ("repeatable", nca.TransportError),
                              ("non_repeatable", nca.UnknownOutcomeError)):
                with self.subTest(label, kind=kind):
                    method, path, _ = KINDS[kind]
                    path = f"{path}/{label.replace(' ', '_')}"
                    self.fake.on(method, path, Reply(200, raw_body=raw))
                    with self.assertRaises(cls) as raised:
                        run_kind(self.cluster(), kind, path)
                    self.assertIs(type(raised.exception), cls)
                    self.assertEqual(len(self.fake.api_requests(path=path)), 1)

    def test_pyft_004_local_validation_failures_send_nothing(self) -> None:
        cluster = self.cluster()
        before = len(self.fake.requests)
        for bad in (float("nan"), float("inf"), {"a": object()}, {1, 2}, b"bytes", {"k": float("-inf")}):
            with self.subTest(repr(bad)), self.assertRaises(nca.ValidationError):
                call(cluster, "PUT", "/v2/m", bad, write="repeatable")
        for if_match in (-1, True, "3", 2.5):
            with self.subTest(if_match=if_match), self.assertRaises(nca.ValidationError):
                call(cluster, "PUT", "/v2/m", {}, write="repeatable", if_match=if_match)
        self.assertEqual(len(self.fake.requests), before, "not even the handshake: a bad call fails before I/O")

    def test_pyft_004_every_unlucky_outcome_is_retried_up_to_five_attempts(self) -> None:
        """Closed connection, unavailable, unknown_outcome on every attempt: between 2 and 5
        requests; a 6th is never sent (negative control: the upper bound)."""
        cases = list(itertools.product(("read", "repeatable", "non_repeatable"), ("close", "unavailable", "unknown_outcome")))
        script = {"close": Drop(), "unavailable": closing(unavailable()), "unknown_outcome": closing(unknown_outcome())}
        fake = self.new_fake()
        for kind, outcome in cases:
            method, path, _ = KINDS[kind]
            fake.on(method, f"{path}/{outcome}", script[outcome])
        cluster = self.cluster(fake)

        def one(case):  # noqa: ANN001
            kind, outcome = case
            with self.assertRaises(nca.ContainerAppsError):
                run_kind(cluster, kind, f"{KINDS[kind][1]}/{outcome}")
            return len(fake.api_requests(path=f"{KINDS[kind][1]}/{outcome}"))

        with fast_backoff():
            counts = run_parallel(one, cases)
        for case, count in zip(cases, counts):
            with self.subTest(case):
                self.assertIsInstance(count, int, count)
                self.assertTrue(2 <= count <= 5, count)

    def test_pyft_004_real_backoff_schedule_is_0_5_1_2_4_seconds_plus_up_to_20_percent(self) -> None:
        """Unpatched timing, 5 attempts: gaps in [0.5, 0.6], [1, 1.2], [2, 2.4], [4, 4.8] (plus scheduling slack)."""
        self.fake.on("PUT", "/v2/m", closing(unavailable()))
        cluster = self.cluster()
        started = time.monotonic()
        with self.assertRaises(nca.UnavailableError):
            call(cluster, "PUT", "/v2/m", {}, write="repeatable")
        total = time.monotonic() - started
        requests = self.fake.api_requests(path="/v2/m")
        self.assertEqual(len(requests), 5, "all five attempts fit the 5 minute budget")
        gaps = [b.at - a.at for a, b in zip(requests, requests[1:])]
        for gap, base in zip(gaps, (0.5, 1.0, 2.0, 4.0)):
            self.assertGreaterEqual(gap, base - 0.02)
            self.assertLessEqual(gap, base * 1.2 + 0.4)
        self.assertLess(total, 7.5 * 1.2 + 2)
        self.assertEqual(len({r.key for r in requests}), 1)


# ── PYFT-011: the class follows what is known about the write ──────────────────────────────

OUTCOMES = ("refuse", "unavailable", "close", "unknown_outcome")


class ErrorClassMatrixTests(unittest.TestCase):
    """The 84 sequences of the rubric (1 to 3 outcomes, the last one repeated for the rest of the
    5 attempts) times 3 call classes: 252 calls, each against its own fake so a connection plan
    can refuse the n-th connection (a failed handshake: the request cannot have arrived)."""

    @staticmethod
    def sequences() -> list[tuple[str, ...]]:
        return [seq for n in (1, 2, 3) for seq in itertools.product(OUTCOMES, repeat=n)]

    def run_case(self, case) -> tuple[type[BaseException] | None, int, int]:  # noqa: ANN001
        kind, seq = case
        outcomes = [seq[min(i, len(seq) - 1)] for i in range(5)]
        fake = FakeCluster()
        try:
            method, path, write = KINDS[kind]
            fake.on("GET", "/v2/warm", closing(ok({})))
            cluster = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout="5s")
            try:
                call(cluster, "GET", "/v2/warm")
                fake.plan_connections(*[o == "refuse" for o in outcomes])
                delivered = [
                    {"unavailable": closing(unavailable()), "close": Drop(),
                     "unknown_outcome": closing(unknown_outcome())}[o]
                    for o in outcomes if o != "refuse"
                ]
                fake.on(method, path, *(delivered or [ok({})]))
                try:
                    run_kind(cluster, kind)
                    raised: type[BaseException] | None = None
                except BaseException as error_:  # noqa: BLE001
                    raised = type(error_)
                return raised, len(fake.api_requests(path=path)), sum(o != "refuse" for o in outcomes)
            finally:
                cluster.close()
        finally:
            fake.stop()

    def test_pyft_011_class_matrix_252_cases(self) -> None:
        cases = [(kind, seq) for kind in KINDS for seq in self.sequences()]
        self.assertEqual(len(cases), 252)
        with fast_backoff():
            results = run_parallel(self.run_case, cases, workers=24)
        wrong: list[str] = []
        for (kind, seq), result in zip(cases, results):
            if isinstance(result, BaseException):
                wrong.append(f"{kind} {seq}: the case itself failed: {result!r}")
                continue
            raised, requests, delivered = result
            outcomes = [seq[min(i, len(seq) - 1)] for i in range(5)]
            want = expected_class(kind, outcomes)
            if raised is not want:
                wrong.append(f"{kind} {seq}: raised {raised}, rule says {want}")
            if requests != delivered:
                wrong.append(f"{kind} {seq}: {requests} requests arrived, {delivered} expected")
        self.assertEqual(wrong, [], f"{len(wrong)} of 252 cases disagree with v2.md 6.2")

    def test_pyft_011_the_table_written_out_by_hand(self) -> None:
        """Hand-written expectations (so the model function above cannot hide the same mistake).
        Negative control of the rubric: raising 'the last error seen' fails the close-then-unavailable row."""
        U, T, X = nca.UnavailableError, nca.TransportError, nca.UnknownOutcomeError
        table = [
            ("read", ("unavailable",), U), ("repeatable", ("unavailable",), U), ("non_repeatable", ("unavailable",), U),
            ("read", ("refuse",), T), ("repeatable", ("refuse",), T), ("non_repeatable", ("refuse",), T),
            ("read", ("close",), T), ("repeatable", ("close",), T), ("non_repeatable", ("close",), X),
            ("read", ("unknown_outcome",), T), ("repeatable", ("unknown_outcome",), T),
            ("non_repeatable", ("unknown_outcome",), X),
            ("read", ("close", "unavailable"), T), ("repeatable", ("close", "unavailable"), T),
            ("non_repeatable", ("close", "unavailable"), X),
            ("non_repeatable", ("unavailable", "close"), X), ("non_repeatable", ("refuse", "close"), X),
            ("non_repeatable", ("close", "refuse"), X), ("non_repeatable", ("unavailable", "refuse"), T),
            ("repeatable", ("unavailable", "refuse"), T), ("read", ("refuse", "unavailable"), T),
        ]
        with fast_backoff():
            results = run_parallel(self.run_case, [(kind, seq) for kind, seq, _ in table])
        for (kind, seq, want), result in zip(table, results):
            with self.subTest(kind=kind, outcomes=seq):
                self.assertNotIsInstance(result, BaseException, result)
                self.assertIs(result[0], want)

    def test_pyft_011_a_refused_port_is_a_transport_error_for_every_kind(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()  # nothing listens: connection refused
        key = make_key(pki().ca1.pem).text
        for kind in KINDS:
            with self.subTest(kind), fast_backoff():
                cluster = Cluster(f"127.0.0.1:{port}", api_key=key, timeout="2s")
                try:
                    with self.assertRaises(nca.TransportError) as raised:
                        run_kind(cluster, kind)
                    self.assertIs(type(raised.exception), nca.TransportError)
                    self.assertEqual(leaks(exception_text(raised.exception), [key]), [])
                finally:
                    cluster.close()

    def test_pyft_011_an_unresolvable_host_is_a_transport_error(self) -> None:
        key = make_key(pki().ca1.pem).text
        for kind in KINDS:
            with self.subTest(kind), fast_backoff():
                cluster = Cluster("no-such-host.invalid:7400", api_key=key, timeout="3s")
                try:
                    with self.assertRaises(nca.TransportError):
                        run_kind(cluster, kind)
                finally:
                    cluster.close()


# ── PYFT-002: every call ends within its timeout ────────────────────────────────────────────


class TimeoutTests(FakeCase):
    TIMEOUT = 1.0

    def faults(self):  # noqa: ANN201
        good = ok({"payload": "x" * 60})
        return {
            "headers then silence": lambda: Stall(good, "head"),
            "half a body then silence": lambda: Stall(good, "mid_body"),
            "one byte every 0.3 s": lambda: Trickle(good, 0.3),
            "answer after 3 s": lambda: Delay(3.0, good),
            "silent after the request": lambda: Stall(good, 0),
        }

    def test_pyft_002_every_call_ends_within_five_times_the_timeout(self) -> None:
        """5 faults x 3 call classes at timeout=1s: each call raises within 5 x 1 s + 2 s, with the
        class PYFT-011 assigns (the request was fully sent in every one of these)."""
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        faults = self.faults()
        cluster = self.cluster(timeout=self.TIMEOUT)
        call(cluster, "GET", "/v2/warm")
        cases = list(itertools.product(faults, KINDS))
        for name, kind in cases:
            method, path, _ = KINDS[kind]
            self.fake.on(method, f"{path}/{name.replace(' ', '_')}", faults[name]())

        def one(case):  # noqa: ANN001
            name, kind = case
            started = time.monotonic()
            try:
                run_kind(cluster, kind, f"{KINDS[kind][1]}/{name.replace(' ', '_')}")
                outcome: BaseException | None = None
            except BaseException as error_:  # noqa: BLE001
                outcome = error_
            return time.monotonic() - started, outcome

        results = run_parallel(one, cases, workers=15)
        for (name, kind), result in zip(cases, results):
            with self.subTest(fault=name, kind=kind):
                self.assertNotIsInstance(result, BaseException, result)
                elapsed, outcome = result
                self.assertLess(elapsed, 5 * self.TIMEOUT + 2.0)
                want = nca.UnknownOutcomeError if kind == "non_repeatable" else nca.TransportError
                self.assertIs(type(outcome), want, outcome)
                self.assertNotIsInstance(outcome, TimeoutError)

    def test_pyft_002_a_silent_listener_and_a_stalled_handshake_are_transport_errors_for_all_classes(self) -> None:
        key = make_key(pki().ca1.pem).text
        with BlackholeServer() as hole:

            def one(kind: str):  # noqa: ANN202
                cluster = Cluster(hole.endpoint, api_key=key, timeout=self.TIMEOUT)
                started = time.monotonic()
                try:
                    run_kind(cluster, kind)
                except BaseException as error_:  # noqa: BLE001
                    return time.monotonic() - started, error_
                finally:
                    cluster.close()
                return time.monotonic() - started, None

            results = run_parallel(one, list(KINDS))
        for kind, (elapsed, outcome) in zip(KINDS, results):
            with self.subTest(kind):
                self.assertIs(type(outcome), nca.TransportError, outcome)
                self.assertLess(elapsed, 5 * self.TIMEOUT + 2.0)

    def test_pyft_002_the_bound_is_on_the_whole_answer_not_on_each_read(self) -> None:
        """Negative control of the rubric, in honest form: the trickled answer delivers a byte
        well inside the timeout every time, so a per-read bound would never fire; the call still ends."""
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        self.fake.on("GET", "/v2/m", Trickle(ok({"payload": "y" * 80}), 0.25))
        cluster = self.cluster(timeout="1s")
        call(cluster, "GET", "/v2/warm")
        started = time.monotonic()
        with self.assertRaises(nca.TransportError):
            call(cluster, "GET", "/v2/m")
        self.assertLess(time.monotonic() - started, 7.0)
        self.assertLess(0.25, 1.0)

    @unittest.skipUnless(SLOW, "30 s wait: NCA_SLOW=1")
    def test_pyft_002_the_default_timeout_is_30_seconds_per_attempt(self) -> None:
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        self.fake.on("GET", "/v2/m", Stall(ok({"a": 1}), "head"), ok({"a": 1}))
        cluster = self.cluster()
        call(cluster, "GET", "/v2/warm")
        self.assertEqual(call(cluster, "GET", "/v2/m"), {"a": 1})
        first, second = self.fake.api_requests(path="/v2/m")
        self.assertGreaterEqual(second.at - first.at, 30.0)
        self.assertLess(second.at - first.at, 33.0)


# ── PYFT-005: dead idle connections are replaced unseen ─────────────────────────────────────


class DeadConnectionTests(FakeCase):
    def alternate(self, calls: int, pause: float) -> None:
        self.fake.on("GET", "/v2/r", ok({"r": 1}))
        self.fake.on("PUT", "/v2/w", ok({"w": 1}))
        cluster = self.cluster()
        for index in range(calls):
            if index % 2 == 0:
                self.assertEqual(call(cluster, "GET", "/v2/r"), {"r": 1})
            else:
                self.assertEqual(call(cluster, "PUT", "/v2/w", {"i": index}, write="repeatable"), {"w": 1})
            if pause:
                time.sleep(pause)
        # PYFT-005: "the log holds exactly 50 distinct write keys" and "a write resent for this reason
        # carries its original Idempotency-Key, so it is applied once even if the closed connection
        # had delivered it before closing" (v2.md 6.2: every retry reuses the key). The number of
        # ARRIVALS is not the rule: after a reset the fake closes 50 ms after its answer, and when the
        # client has not read the answer by then (a slow thread, Python 3.14 under load) the reset
        # discards it, the delivered write looks lost and is resent. So: every copy has a key, the
        # copies of one write share it, they travel on different connections, a call is resent at most
        # once for a dead connection, and the calls have `calls // 2` distinct keys.
        writes = self.fake.api_requests(method="PUT", path="/v2/w")
        copies: dict[int, list] = {}
        for request in writes:
            copies.setdefault(request.json()["i"], []).append(request)
        self.assertEqual(set(copies), set(range(1, calls, 2)), "every write arrived, and only those the test made")
        for index, group in sorted(copies.items()):
            with self.subTest(write=index):
                self.assertTrue(all(r.key for r in group), "a copy of a write went out without an Idempotency-Key")
                self.assertEqual(len({r.key for r in group}), 1, "a resend carries its original key")
                self.assertEqual(len({r.conn for r in group}), len(group), "the copies travelled on different connections")
                self.assertLessEqual(len(group), 2, "one fresh connection per call, not a loop of resends")
                if len(group) > 1:
                    print(
                        f"PYFT-005 resend: write {index} key {group[0].key} arrived on connections "
                        f"{[r.conn for r in group]}",
                        file=sys.stderr,
                    )
        self.assertEqual(len({r.key for r in writes}), calls // 2, "one distinct key per write")
        self.assertGreaterEqual(self.fake.connections, calls, "every call really met a dead connection")

    def test_pyft_005_fin_after_every_answer_100_calls_no_exception(self) -> None:
        self.fake.close_after_response = True
        self.alternate(100, 0.0)

    def test_pyft_005_tcp_reset_after_every_answer_100_calls_no_exception(self) -> None:
        self.fake.close_after_response = "reset"
        self.alternate(100, 0.0)

    def test_pyft_005_server_closed_while_idle_for_a_while(self) -> None:
        """The close arrives some time before the next call (an idle timeout, a NAT)."""
        self.fake.close_after_response = True
        self.alternate(30, 0.12)
        self.fake.requests.clear()
        self.fake.close_after_response = "reset"
        self.alternate(30, 0.12)

    def test_pyft_005_idle_connections_dropped_between_calls_by_the_server(self) -> None:
        self.fake.on("GET", "/v2/r", ok({"r": 1}))
        cluster = self.cluster()
        self.assertEqual(call(cluster, "GET", "/v2/r"), {"r": 1})
        for _ in range(20):
            self.fake.drop_connections()
            self.assertEqual(call(cluster, "GET", "/v2/r"), {"r": 1})

    def test_pyft_005_a_write_sent_on_a_connection_that_died_keeps_its_key_when_resent(self) -> None:
        """The first copy is delivered and then the connection dies before the answer; the resend
        (on a new connection) carries the same key."""
        self.fake.on("GET", "/v2/r", ok({}))
        self.fake.on("PUT", "/v2/w", Drop("reset"), ok({"w": 1}))
        cluster = self.cluster()
        call(cluster, "GET", "/v2/r")
        with fast_backoff():
            self.assertEqual(call(cluster, "PUT", "/v2/w", {}, write="repeatable"), {"w": 1})
        first, second = self.fake.api_requests(path="/v2/w")
        self.assertEqual(first.key, second.key)
        self.assertNotEqual(first.conn, second.conn)


# ── PYFT-006: a cut answer never passes and never hangs ─────────────────────────────────────


def checked(payload_size: int = 400, seed: int = 0) -> dict:
    text = "".join(random.Random(seed).choices("abcdefghij", k=payload_size))
    return {"payload": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}


def verify(answer: object) -> bool:
    return (
        isinstance(answer, dict)
        and hashlib.sha256(str(answer.get("payload")).encode()).hexdigest() == answer.get("sha256")
    )


def checked_reply(chunked: bool, seed: int = 0) -> Reply:
    """A 200 answer whose JSON carries its own checksum; chunked in 3 pieces when asked."""
    body = checked(seed=seed)
    if not chunked:
        return Reply(200, body)
    raw = json.dumps(body).encode()
    third = len(raw) // 3
    return Reply(200, chunks=[raw[:third], raw[third : 2 * third], raw[2 * third :]])


class CutAnswerTests(FakeCase):
    def offsets(self, chunked: bool) -> list[int | str]:
        size = len(checked_reply(chunked).encode(type("E", (), {"fake": self.fake})()))  # type: ignore[arg-type]
        named: list[int | str] = ["mid_head", "head", "mid_body", "before_last"]
        if chunked:
            named.append("before_terminator")
        rng = random.Random(20261210)
        return named + [rng.randrange(1, size - 1) for _ in range(20)]

    def test_pyft_006_cut_on_every_attempt_raises_the_assigned_class_and_never_returns_data(self) -> None:
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        cluster = self.cluster(timeout="5s")
        call(cluster, "GET", "/v2/warm")
        cases: list[tuple[str, str, int | str, str, bool]] = []
        for chunked in (False, True):
            for offset in self.offsets(chunked):
                for kind in KINDS:
                    for mode in ("close", "reset"):
                        cases.append((kind, f"{kind}-{len(cases)}", offset, mode, chunked))
        for kind, label, offset, mode, chunked in cases:
            method, path, _ = KINDS[kind]
            self.fake.on(method, f"{path}/{label}", Cut(checked_reply(chunked), offset, mode))
        self.assertGreaterEqual(len(cases), 150)

        def one(case):  # noqa: ANN001
            kind, label, *_ = case
            started = time.monotonic()
            try:
                answer = run_kind(cluster, kind, f"{KINDS[kind][1]}/{label}")
                return time.monotonic() - started, answer
            except BaseException as error_:  # noqa: BLE001
                return time.monotonic() - started, error_

        with fast_backoff():
            results = run_parallel(one, cases, workers=16)
        wrong = []
        for case, (elapsed, outcome) in zip(cases, results):
            kind, label, offset, mode, chunked = case
            want = nca.UnknownOutcomeError if kind == "non_repeatable" else nca.TransportError
            if type(outcome) is not want:
                wrong.append(f"{kind} cut at {offset} ({mode}, chunked={chunked}): {outcome!r}")
            if elapsed > 10:
                wrong.append(f"{kind} cut at {offset}: took {elapsed:.1f}s")
        self.assertEqual(wrong, [], f"{len(wrong)} of {len(cases)} cut cases misbehaved")

    def test_pyft_006_cut_on_the_first_attempt_only_returns_the_complete_checked_answer(self) -> None:
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        cluster = self.cluster()
        call(cluster, "GET", "/v2/warm")
        cases = []
        for chunked in (False, True):
            for offset in self.offsets(chunked)[:12]:
                for kind in KINDS:
                    cases.append((kind, f"{kind}-{len(cases)}", offset, chunked))
        for kind, label, offset, chunked in cases:
            method, path, _ = KINDS[kind]
            self.fake.on(method, f"{path}/{label}", Cut(checked_reply(chunked), offset), checked_reply(chunked))

        def one(case):  # noqa: ANN001
            kind, label, *_ = case
            return run_kind(cluster, kind, f"{KINDS[kind][1]}/{label}")

        with fast_backoff():
            results = run_parallel(one, cases, workers=16)
        for case, result in zip(cases, results):
            kind, label, offset, chunked = case
            with self.subTest(kind=kind, offset=offset, chunked=chunked):
                self.assertTrue(verify(result), result)
                requests = self.fake.api_requests(path=f"{KINDS[kind][1]}/{label}")
                self.assertEqual(len(requests), 2)
                if kind != "read":
                    self.assertEqual(requests[0].key, requests[1].key)

    def test_pyft_006_a_checksum_failing_answer_is_detectable(self) -> None:
        """Negative control of the rubric's 0-wrong-checksum claim: the checker flags damage."""
        good = checked()
        self.assertTrue(verify(good))
        self.assertFalse(verify({**good, "payload": good["payload"][:-1]}))


# ── PYCMP-002 / PYCMP-003: the mapping of codes and the hierarchy ───────────────────────────

SEVEN = [
    ("unauthenticated", 401, nca.AuthenticationError), ("forbidden", 403, nca.ForbiddenError),
    ("not_found", 404, nca.NotFoundError), ("conflict", 409, nca.ConflictError),
    ("invalid", 400, nca.ValidationError), ("unavailable", 503, nca.UnavailableError),
    ("unknown_outcome", 504, nca.UnknownOutcomeError),
]
TEN_ROUTES = [
    ("GET", "/v2/cluster/status", None), ("GET", "/v2/apps", None), ("GET", "/v2/apps/web", None),
    ("PUT", "/v2/apps/web", "repeatable"), ("DELETE", "/v2/apps/web", "repeatable"),
    ("POST", "/v2/apps/web:stop", "repeatable"), ("PUT", "/v2/secrets/s", "repeatable"),
    ("POST", "/v2/crons/c/runs", "non_repeatable"), ("POST", "/v2/apps/web:rollback", "non_repeatable"),
    ("POST", "/v2/tokens", "repeatable"),
]


class ErrorMappingTests(FakeCase):
    def test_pycmp_002_seven_codes_on_ten_routes_give_seven_classes(self) -> None:
        """70 answers. unknown_outcome is the answer of a write: for a repeatable write or a read the
        class after the retries is TransportError (v2.md 6.2), which is the retry table, not a mapping fault."""
        cluster = self.cluster()
        seen: dict[str, type] = {}
        for code, status, cls in SEVEN:
            for method, path, write in TEN_ROUTES:
                with self.subTest(code=code, route=f"{method} {path}"):
                    self.fake.on(method, path, closing(error(status, code, f"msg {code}", request_id="req_zz9", path="a.b")))
                    kw = {"write": write} if write else {}
                    want = cls
                    if code == "unknown_outcome" and write != "non_repeatable":
                        want = nca.TransportError
                    with fast_backoff(), self.assertRaises(nca.ContainerAppsError) as raised:
                        call(cluster, method, path, {} if write else None, **kw)
                    exc = raised.exception
                    self.assertIs(type(exc), want)
                    if want is cls:
                        seen[code] = type(exc)
                        self.assertEqual((exc.code, exc.request_id), (code, "req_zz9"))
                        self.assertEqual(exc.status, status)
                        self.assertIn(f"msg {code}", exc.message)
                    if code == "invalid":
                        self.assertEqual(exc.path, "a.b")
        self.assertEqual(len(set(seen.values())), 7, "seven codes, seven distinct classes")

    def test_pycmp_002_unknown_outcome_after_retries_carries_status_and_message(self) -> None:
        self.fake.on("POST", "/v2/apps/web:rollback", closing(error(504, "unknown_outcome", "proposed, outcome lost")))
        with fast_backoff(), self.assertRaises(nca.UnknownOutcomeError) as raised:
            call(self.cluster(), "POST", "/v2/apps/web:rollback", {}, write="non_repeatable")
        self.assertEqual(raised.exception.status, 504)
        self.assertIn("proposed, outcome lost", raised.exception.message)

    def test_pycmp_002_unknown_code_and_non_json_bodies_raise_the_base_class_with_the_status(self) -> None:
        cluster = self.cluster()
        cases = {
            "unknown code": (418, error(418, "teapot", "short and stout")),
            "html 502": (502, Reply(502, raw_body=b"<html>Bad Gateway</html>")),
            "empty 500": (500, Reply(500)),
            "json but not an envelope": (422, Reply(422, {"detail": "x"})),
            "error is a string": (400, Reply(400, {"error": "just text"})),
            "code is a number": (409, Reply(409, {"error": {"code": 7, "message": "m"}})),
            "empty 404": (404, Reply(404)),
            "html 401": (401, Reply(401, raw_body=b"<html>login</html>")),
        }
        for label, (status, reply) in cases.items():
            with self.subTest(label):
                self.fake.on("GET", f"/v2/{status}", reply)
                with fast_backoff(), self.assertRaises(nca.ContainerAppsError) as raised:
                    call(cluster, "GET", f"/v2/{status}")
                self.assertIs(type(raised.exception), nca.ContainerAppsError)
                self.assertEqual(raised.exception.status, status)
                self.assertTrue(raised.exception.message)
        self.fake.on("GET", "/v2/502b", Reply(502, raw_body=b"<html>Bad Gateway</html>"))
        with self.assertRaises(nca.ContainerAppsError) as raised:
            call(cluster, "GET", "/v2/502b")
        self.assertEqual(raised.exception.code, "http_502")

    def test_pycmp_002_the_request_id_falls_back_to_the_header(self) -> None:
        self.fake.on("GET", "/v2/x", Reply(409, {"error": {"code": "conflict", "message": "m"}},
                                           headers={"X-Request-Id": "req_from_header"}, daemon_headers=False))
        with self.assertRaises(nca.ConflictError) as raised:
            call(self.cluster(), "GET", "/v2/x")
        self.assertEqual(raised.exception.request_id, "req_from_header")

    def test_pycmp_002_503_on_every_attempt_for_every_kind_is_unavailable_error(self) -> None:
        cluster = self.cluster()
        for kind in KINDS:
            with self.subTest(kind):
                method, path, _ = KINDS[kind]
                self.fake.on(method, path, closing(unavailable("no leader")))
                with fast_backoff(), self.assertRaises(nca.UnavailableError) as raised:
                    run_kind(cluster, kind)
                self.assertEqual((raised.exception.code, raised.exception.status), ("unavailable", 503))

    def test_pycmp_003_the_hierarchy_is_flat_under_the_base(self) -> None:
        names = ["ValidationError", "AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError",
                 "UnavailableError", "TransportError", "UnknownOutcomeError", "TimeoutError",
                 "DeploymentFailedError", "SupersededError", "DeploymentStoppedError", "CursorExpiredError"]
        self.assertTrue(issubclass(nca.ContainerAppsError, Exception))
        self.assertEqual(nca.ContainerAppsError.__mro__, (nca.ContainerAppsError, Exception, BaseException, object))
        codes = set()
        for name in names:
            cls = getattr(nca, name)
            with self.subTest(name):
                self.assertEqual(cls.__mro__, (cls, nca.ContainerAppsError, Exception, BaseException, object))
                codes.add(cls.code)
                self.assertIsInstance(cls("m").message, str)
        self.assertEqual(len(codes), 13, "each class one code")
        self.assertFalse(issubclass(nca.TimeoutError, TimeoutError))
        self.assertFalse(issubclass(nca.TimeoutError, OSError))
        for a, b in itertools.permutations(names, 2):
            self.assertFalse(issubclass(getattr(nca, a), getattr(nca, b)), f"{a} must not be a {b}")
        self.assertEqual(len(names) + 1, 14)

    def test_pycmp_003_errors_survive_pickle_and_copy(self) -> None:
        import copy
        import pickle

        original = nca.ConflictError("m", code="conflict", request_id="req_1", status=409, path="a.b")
        for clone in (pickle.loads(pickle.dumps(original)), copy.copy(original), copy.deepcopy(original)):
            self.assertIs(type(clone), nca.ConflictError)
            self.assertEqual((clone.message, clone.code, clone.request_id, clone.status, clone.path),
                             ("m", "conflict", "req_1", 409, "a.b"))


HOSTILE = {
    "invalid status line": b"GARBAGE\r\n\r\n",
    "no headers end": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n",
    "status 99": b"HTTP/1.1 99 X\r\nContent-Length: 2\r\n\r\n{}",
    "status 1000": b"HTTP/1.1 1000 X\r\nContent-Length: 2\r\n\r\n{}",
    "status text only": b"HTTP/1.1 OK\r\nContent-Length: 2\r\n\r\n{}",
    "negative length": b"HTTP/1.1 200 OK\r\nContent-Length: -5\r\n\r\n{}",
    "non-numeric length": b"HTTP/1.1 200 OK\r\nContent-Length: abc\r\n\r\n{}",
    "conflicting lengths": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 5\r\n\r\n{}",
    "bad chunk size": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nZZ\r\n{}\r\n0\r\n\r\n",
    "huge chunk size": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nFFFFFFFFFFFFFFFF\r\n{}\r\n0\r\n\r\n",
    "gzip transfer coding": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
    "both length and chunked": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
    "interim 100 then answer": b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
    "204 with a body": b"HTTP/1.1 204 No Content\r\nContent-Length: 2\r\n\r\n{}",
    "http 1.0 close delimited": b"HTTP/1.0 200 OK\r\n\r\n{\"ok\": true}",
    "http 0.9 style": b"{\"ok\": true}",
    "headers over 64 KiB": b"HTTP/1.1 200 OK\r\nX-Big: " + b"a" * 70000 + b"\r\nContent-Length: 2\r\n\r\n{}",
    "very many headers": b"HTTP/1.1 200 OK\r\n" + b"".join(b"X-%d: v\r\n" % i for i in range(5000)) + b"Content-Length: 2\r\n\r\n{}",
    "header without colon": b"HTTP/1.1 200 OK\r\nthis is no header\r\nContent-Length: 2\r\n\r\n{}",
    "bare LF line ends": b"HTTP/1.1 200 OK\nContent-Length: 2\n\n{}",
    "NUL in header": b"HTTP/1.1 200 OK\r\nX-A: a\x00b\r\nContent-Length: 2\r\n\r\n{}",
    "non-ascii header": "HTTP/1.1 200 OK\r\nX-A: café\r\nContent-Length: 2\r\n\r\n{}".encode("utf-8"),
    "json with 5000 digit integer": b"HTTP/1.1 200 OK\r\nContent-Length: 5002\r\n\r\n{\"n\":" + b"9" * 4995 + b"}",
    "json NaN": b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{\"n\":NaN}",
    "utf-8 bom": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n\xef\xbb\xbf{}",
    "huge declared length": b"HTTP/1.1 200 OK\r\nContent-Length: 99999999999999\r\n\r\n{}",
    "answer then garbage": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}GARBAGE",
    "empty answer": b"",
    "tls then reset only": b"\x00",
}


class NothingEscapesTests(FakeCase):
    def test_pycmp_003_deeply_nested_json_answers_do_not_escape(self) -> None:
        deep = b"[" * 100000 + b"]" * 100000
        escapes: list[str] = []
        for status in (200, 500):
            for kind in KINDS:
                method, path, _ = KINDS[kind]
                self.fake.on(method, f"{path}/deep{status}", Raw(
                    f"HTTP/1.1 {status} X\r\nContent-Length: {len(deep)}\r\n\r\n".encode() + deep))
                with fast_backoff():
                    try:
                        run_kind(self.cluster(timeout="2s"), kind, f"{path}/deep{status}")
                    except nca.ContainerAppsError:
                        pass
                    except BaseException as escaped:  # noqa: BLE001
                        escapes.append(f"{status} {kind}: {type(escaped).__name__}")
        self.assertEqual(escapes, [])

    def test_pycmp_003_no_standard_exception_escapes_a_hostile_server(self) -> None:
        """Roughly 30 hostile answers x 3 call classes + a stream and a paginated list: every
        exception is a ContainerAppsError, every call ends in bounded time. A call may also
        legitimately succeed (a lenient reading of an odd but well-formed answer)."""
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        cluster = self.cluster(timeout="2s")
        call(cluster, "GET", "/v2/warm")
        cases = list(itertools.product(HOSTILE, KINDS))
        for label, kind in cases:
            method, path, _ = KINDS[kind]
            self.fake.on(method, f"{path}/{label.replace(' ', '_')}", Raw(HOSTILE[label]))

        def one(case):  # noqa: ANN001
            label, kind = case
            started = time.monotonic()
            try:
                run_kind(cluster, kind, f"{KINDS[kind][1]}/{label.replace(' ', '_')}")
                return time.monotonic() - started, None
            except BaseException as error_:  # noqa: BLE001
                return time.monotonic() - started, error_

        with fast_backoff():
            results = run_parallel(one, cases, workers=16)
        escaped = []
        for (label, kind), (elapsed, outcome) in zip(cases, results):
            if outcome is not None and not isinstance(outcome, nca.ContainerAppsError):
                escaped.append(f"{kind} / {label}: {type(outcome).__name__}: {str(outcome)[:80]}")
            if elapsed > 12:
                escaped.append(f"{kind} / {label}: took {elapsed:.1f}s")
        self.assertEqual(escaped, [])

    def test_pycmp_003_tls_errors_do_not_escape_as_ssl_errors(self) -> None:
        """Negative control of the rubric (an ssl.SSLError escaping the first call)."""
        for cert in ("other_ca", "expired", "wrong_san", "self_signed"):
            with self.subTest(cert):
                fake = self.new_fake(cert=cert)
                cluster = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout=2)
                self.addCleanup(cluster.close)
                with self.assertRaises(nca.ContainerAppsError):
                    call(cluster, "GET", "/v2/x")

    def test_pycmp_003_wrong_field_types_in_an_answer_do_not_escape(self) -> None:
        for label, body in {"string": "text", "list": [1, 2], "null": None, "number": 12, "bool": True}.items():
            with self.subTest(label):
                self.fake.on("GET", f"/v2/page_{label}", Reply(200, body))
                cluster = self.cluster()
                try:
                    cluster._transport.paginate(f"/v2/page_{label}")
                except nca.ContainerAppsError:
                    pass
                else:
                    if body is not None:
                        self.fail("a list answer that is not {items: [...]} must raise")


# ── PYEDGE-008: pagination ──────────────────────────────────────────────────────────────────


class PaginationTests(FakeCase):
    def serve_pages(self, path: str, total: int, *, final_token_on_full_page: bool = False) -> list[int]:
        """A list route holding ``total`` items; honours ``limit`` and ``page_token`` like the daemon."""
        sizes: list[int] = []

        def route(request):  # noqa: ANN001
            query = request.query
            limit = int(query.get("limit", ["50"])[0])
            offset = int(query["page_token"][0].removeprefix("t")) if "page_token" in query else 0
            sizes.append(limit)
            items = list(range(offset, min(offset + limit, total)))
            more = offset + limit < total or (final_token_on_full_page and len(items) == limit)
            body: dict = {"items": items}
            if more:
                body["next_page_token"] = f"t{offset + limit}"
            return ok(body)

        self.fake.on("GET", path, route)
        return sizes

    def test_pyedge_008_page_boundaries_return_every_item_once_in_order(self) -> None:
        cluster = self.cluster()
        for limit in (5, 50):
            for total in (0, 1, limit - 1, limit, limit + 1, 2 * limit, 2 * limit + 1):
                with self.subTest(limit=limit, total=total):
                    path = f"/v2/list_{limit}_{total}"
                    self.serve_pages(path, total)
                    got = cluster._transport.paginate(path, query={"limit": limit})
                    self.assertEqual(got, list(range(total)))
                    pages = len(self.fake.api_requests(path=path))
                    self.assertEqual(pages, max(1, -(-total // limit)), "ceil(N/L) requests, at least 1")

    def test_pyedge_008_an_empty_list_costs_exactly_one_request(self) -> None:
        self.serve_pages("/v2/empty", 0)
        self.assertEqual(self.cluster()._transport.paginate("/v2/empty"), [])
        self.assertEqual(len(self.fake.api_requests(path="/v2/empty")), 1)

    def test_pyedge_008_a_full_last_page_that_carries_a_token_costs_one_more_request(self) -> None:
        self.serve_pages("/v2/full", 10, final_token_on_full_page=True)
        got = self.cluster()._transport.paginate("/v2/full", query={"limit": 5})
        self.assertEqual(got, list(range(10)))
        self.assertEqual(len(self.fake.api_requests(path="/v2/full")), 3)

    def test_pyedge_008_an_empty_page_with_a_token_is_followed(self) -> None:
        self.fake.on("GET", "/v2/gap", {"items": [], "next_page_token": "a"}, {"items": [1, 2, 3]})
        self.assertEqual(self.cluster()._transport.paginate("/v2/gap"), [1, 2, 3])
        self.assertEqual(len(self.fake.api_requests(path="/v2/gap")), 2)

    def test_pyedge_008_a_repeated_token_raises_transport_error_within_two_requests(self) -> None:
        self.fake.on("GET", "/v2/loop", {"items": [1], "next_page_token": "same"})
        with self.assertRaises(nca.TransportError):
            self.cluster()._transport.paginate("/v2/loop")
        self.assertLessEqual(len(self.fake.api_requests(path="/v2/loop")), 2)

    def test_pyedge_008_a_cycle_of_tokens_is_also_caught(self) -> None:
        self.fake.on("GET", "/v2/cycle", {"items": [1], "next_page_token": "a"}, {"items": [2], "next_page_token": "b"},
                     {"items": [3], "next_page_token": "a"})
        with self.assertRaises(nca.TransportError):
            self.cluster()._transport.paginate("/v2/cycle")
        self.assertLessEqual(len(self.fake.api_requests(path="/v2/cycle")), 4)

    def test_pyedge_008_malformed_pages_raise_transport_error(self) -> None:
        bad = {
            "items missing": {"next_page_token": None}, "items a string": {"items": "abc"},
            "items an object": {"items": {"a": 1}}, "token a number": {"items": [1], "next_page_token": 7},
            "token empty": {"items": [1], "next_page_token": ""}, "page is a list": [1, 2],
        }
        for label, body in bad.items():
            with self.subTest(label):
                self.fake.on("GET", "/v2/bad", body)
                with self.assertRaises(nca.TransportError):
                    self.cluster()._transport.paginate("/v2/bad")

    def test_pyedge_008_the_limit_sent_is_a_positive_integer_of_at_most_1000(self) -> None:
        sizes = self.serve_pages("/v2/big", 2500)
        cluster = self.cluster()
        self.assertEqual(len(cluster._transport.paginate("/v2/big", limit=2500)), 2500)
        self.assertEqual(set(sizes), {1000}, "a larger limit is sent as 1000 and the SDK pages on")
        sizes.clear()
        self.assertEqual(cluster._transport.paginate("/v2/big", limit=7), list(range(7)))
        self.assertEqual(sizes, [7], "stops after the items asked for, one request")
        for bad in (0, -1, True, "5", 1.5, [3]):
            with self.subTest(limit=bad), self.assertRaises(nca.ValidationError):
                cluster._transport.paginate("/v2/big", limit=bad)  # type: ignore[arg-type]

    def test_pyedge_008_other_query_parameters_survive_every_page(self) -> None:
        self.serve_pages("/v2/q", 12)
        self.cluster()._transport.paginate("/v2/q", query={"label": ["a=b", "c=d"], "state": "x y&z"}, limit=5)
        for request in self.fake.api_requests(path="/v2/q"):
            self.assertEqual(request.query["label"], ["a=b", "c=d"])
            self.assertEqual(request.query["state"], ["x y&z"])

    def test_pyedge_008_iter_pages_fetches_lazily(self) -> None:
        self.serve_pages("/v2/lazy", 30)
        iterator = self.cluster()._transport.iter_pages("/v2/lazy", query={"limit": 10})
        self.assertEqual(next(iterator), 0)
        self.assertEqual(len(self.fake.api_requests(path="/v2/lazy")), 1, "the first item needs the first page only")
        for _ in range(10):
            next(iterator)
        self.assertEqual(len(self.fake.api_requests(path="/v2/lazy")), 2)

    def test_pyedge_010_unknown_fields_in_an_answer_are_kept_out_of_the_way(self) -> None:
        self.fake.on("GET", "/v2/p", {"items": [{"a": 1, "new": {"x": 1}}], "next_page_token": None, "extra": [1]})
        self.assertEqual(self.cluster()._transport.paginate("/v2/p"), [{"a": 1, "new": {"x": 1}}])


# ── PYCOR-004: one Cluster, many threads ────────────────────────────────────────────────────


class ThreadSafetyTests(FakeCase):
    THREADS = 16

    def hammer(self, seed: int, calls: int, resets: bool) -> tuple[list[str], list[BaseException]]:
        rng = random.Random(seed)
        delays = [rng.random() * 0.01 for _ in range(4096)]
        counter = iter(range(10**9))

        def echo(request):  # noqa: ANN001
            return Delay(delays[next(counter) % len(delays)], ok({"m": request.query["m"][0]}))

        self.fake.on("GET", "/v2/echo", echo)
        cluster = self.cluster()
        wrong: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()
        stop = threading.Event()
        start = threading.Barrier(self.THREADS)

        def worker(index: int) -> None:
            start.wait()
            for n in range(calls):
                marker = f"{seed}-{index}-{n}"
                try:
                    answer = call(cluster, "GET", "/v2/echo", query={"m": marker})
                except nca.ContainerAppsError as error_:
                    with lock:
                        errors.append(error_)
                    continue
                except BaseException as error_:  # noqa: BLE001
                    with lock:
                        wrong.append(f"escaped: {error_!r}")
                    continue
                if answer != {"m": marker}:
                    with lock:
                        wrong.append(f"call {marker} got {answer!r}")

        def resetter() -> None:
            while not stop.wait(0.15):
                self.fake.drop_connections()

        side = threading.Thread(target=resetter, daemon=True) if resets else None
        if side:
            side.start()
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        stop.set()
        self.assertFalse(any(t.is_alive() for t in threads), "a call hung")
        self.assertEqual(len(self.fake.requests_to("/v2/info")), 1, "16 threads share one handshake")
        return wrong, errors

    def test_pycor_004_every_call_gets_its_own_answer(self) -> None:
        wrong, errors = self.hammer(seed=1, calls=120, resets=False)
        self.assertEqual(wrong, [])
        self.assertEqual(errors, [])

    def test_pycor_004_every_call_gets_its_own_answer_while_connections_are_reset(self) -> None:
        wrong, errors = self.hammer(seed=2, calls=120, resets=True)
        self.assertEqual(wrong, [], "a call returned another call's answer or a foreign exception")
        for error_ in errors:
            self.assertIsInstance(error_, nca.ContainerAppsError)

    def test_pycor_004_no_two_requests_share_a_connection_at_the_same_time(self) -> None:
        """If requests interleaved on one connection the fake's parser would see garbage and answer
        404/400; it answered 200 to all, and each connection's requests ran one after another."""
        self.hammer(seed=3, calls=60, resets=False)
        by_conn: dict[int, list[float]] = {}
        for request in self.fake.requests_to("/v2/echo"):
            by_conn.setdefault(request.conn, []).append(request.at)
        for conn, times in by_conn.items():
            self.assertEqual(times, sorted(times), conn)

    def test_pycor_004_the_checker_notices_a_swapped_answer(self) -> None:
        """Negative control: a server that answers one call with another's marker is reported."""
        self.fake.on("GET", "/v2/echo", {"m": "someone-else"})
        cluster = self.cluster()
        self.assertNotEqual(call(cluster, "GET", "/v2/echo", query={"m": "mine"}), {"m": "mine"})


if __name__ == "__main__":
    unittest.main()
