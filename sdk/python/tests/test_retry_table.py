"""The retry table of ``docs/api/v2.md`` section 6.2, played against real SDK methods of every request kind.

Records covered (launch blockers marked *): PYFT-003* (a key on writes marked W or N only: one per call,
the same on every resend, none on any read, including the four reads that are POSTs), PYFT-004* (what is
retried, what is not, at most 5 attempts), PYFT-011* (the class raised when the budget runs out), PYFT-002
(the call ends within the 5 minute budget), PYCMP-002 (the mapped classes); plan acceptance SDK-05, SDK-06.

The request kinds (the Kind column of section 11):

- GET read: ``apps.get``, ``usage.query``;
- read POST: ``images.resolve``, ``usage.costs``, ``registries.test``, ``webhooks.test``;
- repeatable write: ``apps.stop`` (POST), ``apps.deploy`` (PUT), ``apps.remove`` (DELETE), ``secrets.set`` (PUT);
- non-repeatable write: ``apps.restart``, ``apps.rollback``, ``secrets.rotate``, ``crons.runs.trigger``.

Every answer of the scripts below ends its connection, so each attempt opens a new one and a connection plan
(``FakeCluster.plan_connections``) can refuse the n-th attempt before its TLS handshake.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import re
import time
import unittest
from typing import Any, Callable
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import _transport
from support import Cut, Drop, FakeCase, Hang, Reply, call, error, fast_backoff, ok, run_parallel, unavailable, unknown_outcome
from support.wire_table import ROWS, Row

GET_READS = ["apps.get", "usage.query"]
POST_READS = ["images.resolve", "usage.costs", "registries.test", "webhooks.test"]
REPEATABLE = ["apps.stop", "apps.deploy", "apps.remove", "secrets.set"]
NON_REPEATABLE = ["apps.restart", "apps.rollback", "secrets.rotate", "crons.runs.trigger"]
BY_ID = {row.id: row for row in ROWS}
SAMPLE = [BY_ID[i] for i in GET_READS + POST_READS + REPEATABLE + NON_REPEATABLE]
KEY = re.compile(r"[0-9a-f]{32}")


def closing(reply: Reply) -> Reply:
    reply.close = True
    return reply


def answer(row: Row) -> Reply:
    return closing(Reply(row.status, row.response))


def group(row: Row) -> str:
    if row.id in NON_REPEATABLE:
        return "non_repeatable"
    if row.id in REPEATABLE:
        return "repeatable"
    return "read"


class TableCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.on("GET", "/v2/warm", closing(ok({})))
        self.client = self.cluster()
        call(self.client, "GET", "/v2/warm")  # the handshake and a warm-up read, on connections that are closed

    def play(self, row: Row, *script: Any, client: Any = None, refuse: tuple[bool, ...] = ()) -> tuple[Any, list[Any]]:
        """One call of ``row`` against ``script``; the result or the raised exception, and the requests that arrived."""
        self.fake.requests.clear()
        self.fake.on(row.method, row.path, *script)
        self.fake.plan_connections(*refuse)
        try:
            result: Any = row.call(client or self.client)
        except Exception as caught:  # noqa: BLE001 - classified by the caller
            result = caught
        finally:
            self.fake.plan_connections()
        return result, self.fake.api_requests(method=row.method, path=row.path)

    def assert_keys(self, row: Row, requests: list[Any]) -> None:
        keys = [r.key for r in requests]
        if group(row) == "read":
            self.assertEqual(keys, [None] * len(keys), f"{row.id}: a read carries no Idempotency-Key, whatever its method")
            for request in requests:
                self.assertNotIn("idempotency-key", request.headers, row.id)
        else:
            self.assertTrue(all(k and KEY.fullmatch(k) for k in keys), f"{row.id}: {keys}")
            self.assertEqual(len(set(keys)), 1, f"{row.id}: every resend keeps the key of its call")
            self.assertEqual(len({r.body for r in requests}), 1, f"{row.id}: the body is resent unchanged")


class SampleTests(unittest.TestCase):
    def test_the_sample_has_every_request_kind_including_the_four_reads_that_are_posts(self) -> None:
        self.assertEqual({r.kind for r in SAMPLE if r.id in GET_READS + POST_READS}, {"read"})
        self.assertEqual({r.method for r in SAMPLE if r.id in POST_READS}, {"POST"})
        self.assertEqual({r.method for r in SAMPLE if r.id in GET_READS}, {"GET"})
        self.assertEqual({r.kind for r in SAMPLE if r.id in REPEATABLE}, {"W"})
        self.assertEqual({r.method for r in SAMPLE if r.id in REPEATABLE}, {"POST", "PUT", "DELETE"})
        self.assertEqual({r.kind for r in SAMPLE if r.id in NON_REPEATABLE}, {"N"})
        self.assertEqual(len(SAMPLE), 14)


# ── what is retried ─────────────────────────────────────────────────────────────────────────


class RetriedFailureTests(TableCase):
    FAILURES: dict[str, Callable[[Row], Any]] = {
        "connection reset after the request": lambda row: Drop("reset"),
        "end of stream after the request": lambda row: Drop(),
        "answer cut inside its headers": lambda row: Cut(Reply(row.status, row.response), "mid_head"),
        "answer cut inside its body": lambda row: Cut(Reply(row.status, row.response), "mid_body"),
        "503 unavailable": lambda row: closing(unavailable("no leader", request_id="req_0001")),
        "504 unknown_outcome": lambda row: closing(unknown_outcome()),
    }

    def test_pyft_004_each_retried_failure_is_repaired_by_the_next_attempt_in_every_kind(self) -> None:
        """PYFT-004*, PYFT-003*: one lost attempt, then the answer: the call returns it after exactly 2 requests; a write's
        two copies carry one key, a read's carry none (the four read POSTs included)."""
        for row in SAMPLE:
            for name, make in self.FAILURES.items():
                with self.subTest(row.id, failure=name), fast_backoff():
                    result, requests = self.play(row, make(row), answer(row))
                    self.assertNotIsInstance(result, Exception, f"{row.id} / {name}: {result!r}")
                    assert row.check is not None
                    row.check(result, self)
                    self.assertEqual(len(requests), 2)
                    self.assert_keys(row, requests)

    def test_pyft_004_a_refused_connection_and_a_failed_handshake_are_retried_without_a_request_arriving(self) -> None:
        """PYFT-004*: the first connection is closed before its TLS handshake (what a refusal or a reset during the
        handshake looks like): nothing reached the daemon, the second attempt succeeds with the single request."""
        for row in SAMPLE:
            for refused in (1, 2, 4):
                with self.subTest(row.id, refused=refused), fast_backoff():
                    result, requests = self.play(row, answer(row), refuse=(True,) * refused)
                    self.assertNotIsInstance(result, Exception, f"{row.id}: {result!r}")
                    assert row.check is not None
                    row.check(result, self)
                    self.assertEqual(len(requests), 1, "the refused attempts never delivered a request")
                    self.assert_keys(row, requests)

    def test_pyft_004_a_call_that_needs_exactly_five_attempts_still_succeeds_and_makes_exactly_five(self) -> None:
        """PYFT-004*: four failures then the answer: the fifth attempt is allowed; nothing further is sent."""
        for row in SAMPLE:
            with self.subTest(row.id), fast_backoff():
                script = [Drop(), closing(unavailable()), Drop("reset"), closing(unknown_outcome()), answer(row)]
                result, requests = self.play(row, *script)
                self.assertNotIsInstance(result, Exception, f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 5)
                self.assert_keys(row, requests)

    def test_pyft_004_a_timed_out_attempt_is_retried_with_the_same_key(self) -> None:
        """PYFT-004*: an attempt that gets no answer within the client's timeout is retried (all 14 methods in parallel
        at ``timeout=0.4``); the second attempt carries the same key (none for a read)."""
        client = self.cluster(timeout=0.4)
        call(client, "GET", "/v2/warm")

        def one(row: Row) -> tuple[Any, list[Any], float]:
            self.fake.on(row.method, row.path, Hang(), answer(row))
            started = time.monotonic()
            try:
                result: Any = row.call(client)
            except Exception as caught:  # noqa: BLE001
                result = caught
            return result, self.fake.api_requests(method=row.method, path=row.path), time.monotonic() - started

        with fast_backoff():
            outcomes = run_parallel(one, SAMPLE, workers=14)
        for row, outcome in zip(SAMPLE, outcomes):
            with self.subTest(row.id):
                self.assertNotIsInstance(outcome, BaseException, outcome)
                result, requests, elapsed = outcome
                self.assertNotIsInstance(result, Exception, f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 2)
                self.assert_keys(row, requests)
                self.assertGreaterEqual(elapsed, 0.35, "the first attempt waited for its whole timeout")
                self.assertLess(elapsed, 4.0)

    def test_pyft_003_two_calls_never_share_a_key_and_no_read_ever_carries_one(self) -> None:
        """PYFT-003*: each method called twice: the two calls of a write have different keys; the two of a read none."""
        for row in SAMPLE:
            with self.subTest(row.id):
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, Reply(row.status, row.response))
                row.call(self.client)
                row.call(self.client)
                sent = self.fake.api_requests(method=row.method, path=row.path)
                self.assertEqual(len(sent), 2)
                if group(row) == "read":
                    self.assertEqual([r.key for r in sent], [None, None])
                else:
                    self.assertEqual(len({r.key for r in sent}), 2)
                    self.assertTrue(all(KEY.fullmatch(r.key or "") for r in sent))

    def test_negative_control_the_key_check_would_notice_a_key_on_a_read_post_and_a_key_that_changes(self) -> None:
        """The assertions above are not vacuous: a request list with a key on a read, or a key that differs between the
        copies of a write, fails ``assert_keys``."""
        class Fake:
            def __init__(self, key: str | None, body: bytes = b"{}") -> None:
                self.key, self.body, self.headers = key, body, ({"idempotency-key": key} if key else {})

        read, write = BY_ID["images.resolve"], BY_ID["apps.restart"]
        with self.assertRaises(AssertionError):
            self.assert_keys(read, [Fake("a" * 32)])
        with self.assertRaises(AssertionError):
            self.assert_keys(write, [Fake("a" * 32), Fake("b" * 32)])
        with self.assertRaises(AssertionError):
            self.assert_keys(write, [Fake(None)])
        self.assert_keys(write, [Fake("a" * 32), Fake("a" * 32)])


# ── what is not retried ─────────────────────────────────────────────────────────────────────


class NotRetriedTests(TableCase):
    ANSWERS: list[tuple[str, Callable[[], Reply], type[Exception], str, int]] = [
        ("400", lambda: error(400, "invalid", "bad", path="x"), nca.ValidationError, "invalid", 400),
        ("401", lambda: error(401, "unauthenticated", "bad key"), nca.AuthenticationError, "unauthenticated", 401),
        ("403", lambda: error(403, "forbidden", "scope"), nca.ForbiddenError, "forbidden", 403),
        ("404", lambda: error(404, "not_found", "absent"), nca.NotFoundError, "not_found", 404),
        ("409", lambda: error(409, "conflict", "stale"), nca.ConflictError, "conflict", 409),
        ("410 cursor_expired", lambda: error(410, "cursor_expired", "old"), nca.CursorExpiredError, "cursor_expired", 410),
        ("500 internal", lambda: error(500, "internal", "bug"), nca.ContainerAppsError, "internal", 500),
        ("501 not_implemented", lambda: error(501, "not_implemented", "no"), nca.ContainerAppsError, "not_implemented", 501),
        ("502 proxy page", lambda: Reply(502, raw_body=b"<html>bad gateway</html>"), nca.ContainerAppsError, "http_502", 502),
        ("429 too many", lambda: Reply(429, raw_body=b"slow down"), nca.ContainerAppsError, "http_429", 429),
        ("408 request timeout", lambda: Reply(408, {"error": {"code": "timeout", "message": "t"}}), nca.ContainerAppsError, "timeout", 408),
    ]

    def test_pyft_004_every_other_status_is_final_after_one_request_in_every_kind(self) -> None:
        """PYFT-004*, PYCMP-002: the statuses and codes outside 503/504 end the call at once with the mapped class, the
        answer's code and status, and exactly one request (nothing is resent, whatever the kind)."""
        for row in SAMPLE:
            for name, make, cls, code, status in self.ANSWERS:
                with self.subTest(row.id, answer=name), fast_backoff():
                    result, requests = self.play(row, make())
                    self.assertIs(type(result), cls, f"{row.id} / {name}: {result!r}")
                    self.assertEqual((result.code, result.status), (code, status))
                    self.assertEqual(len(requests), 1)
                    if group(row) != "read":
                        self.assertTrue(KEY.fullmatch(requests[0].key or ""))

    def test_pysec_003_every_redirect_is_final_and_a_transport_error_after_one_request(self) -> None:
        """PYSEC-003*, PYFT-004*: 300 to 399 (with and without a Location) raise ``TransportError`` naming the status,
        never ``UnknownOutcomeError`` (nothing was applied), and are never resent."""
        statuses = (300, 301, 302, 303, 304, 305, 307, 308, 399)
        for row in SAMPLE:
            for status in statuses:
                with self.subTest(row.id, status=status), fast_backoff():
                    headers = {} if status in (304, 399) else {"Location": "https://elsewhere.invalid/v2/info"}
                    result, requests = self.play(row, Reply(status, headers=headers))
                    self.assertIs(type(result), nca.TransportError, f"{row.id} / {status}: {result!r}")
                    self.assertEqual(result.status, status)
                    self.assertIn(str(status), result.message)
                    self.assertEqual(len(requests), 1)

    def test_pyft_004_a_failed_certificate_verification_is_final_for_every_kind(self) -> None:
        """PYFT-004*: a certificate that does not verify (expired, wrong name, unknown CA) is one connection and one
        ``TransportError``, never ``UnknownOutcomeError`` and never resent; no request is sent over it."""
        for cert in ("expired", "wrong_san", "other_ca"):
            for row in (BY_ID["apps.get"], BY_ID["images.resolve"], BY_ID["apps.stop"], BY_ID["apps.restart"]):
                with self.subTest(cert=cert, row=row.id), fast_backoff():
                    fake = self.new_fake(cert=cert)
                    client = self.cluster(fake)
                    with self.assertRaises(nca.TransportError) as raised:
                        row.call(client)
                    self.assertIs(type(raised.exception), nca.TransportError)
                    self.assertEqual(fake.accepted, 1, "verification failures are not retried")
                    self.assertEqual(fake.requests, [], "no request was written over an unverified connection")

    def test_pyft_004_a_closed_client_sends_nothing_and_raises_transport_error(self) -> None:
        for row in SAMPLE:
            with self.subTest(row.id):
                client = self.cluster()
                call(client, "GET", "/v2/warm")
                client.close()
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, Reply(row.status, row.response))
                with self.assertRaises(nca.TransportError) as raised:
                    row.call(client)
                self.assertIs(type(raised.exception), nca.TransportError)
                self.assertEqual(self.fake.api_requests(), [])


# ── what is raised when the budget runs out ─────────────────────────────────────────────────


class ExhaustedBudgetTests(TableCase):
    def test_pyft_011_five_503_answers_are_unavailable_error_for_every_kind(self) -> None:
        """PYFT-011*: ``UnavailableError`` carrying the daemon's code, message, request id and status; 5 requests, one key."""
        for row in SAMPLE:
            with self.subTest(row.id), fast_backoff():
                result, requests = self.play(row, closing(unavailable("no leader elected", request_id="req_feature")))
                self.assertIs(type(result), nca.UnavailableError, f"{row.id}: {result!r}")
                self.assertEqual((result.code, result.message, result.request_id, result.status),
                                 ("unavailable", "no leader elected", "req_feature", 503))
                self.assertEqual(len(requests), 5)
                self.assert_keys(row, requests)

    def test_pyft_011_five_attempts_that_never_reached_the_daemon_are_transport_error_for_every_kind(self) -> None:
        """PYFT-011*: five connections closed before the handshake: ``TransportError`` also for the four non-repeatable
        writes (nothing can have happened), 0 requests."""
        for row in SAMPLE:
            with self.subTest(row.id), fast_backoff():
                result, requests = self.play(row, answer(row), refuse=(True,) * 5)
                self.assertIs(type(result), nca.TransportError, f"{row.id}: {result!r}")
                self.assertEqual(requests, [])

    def test_pyft_011_five_lost_answers_are_unknown_outcome_only_for_a_non_repeatable_write(self) -> None:
        """PYFT-011*: the request arrived five times and no answer did: ``UnknownOutcomeError`` for the four
        non-repeatable writes, ``TransportError`` for every other kind; 5 requests, one key (none for a read)."""
        for row in SAMPLE:
            for name, script in {"dropped": [Drop()], "reset": [Drop("reset")], "cut": [Cut(Reply(row.status, row.response), "mid_body")]}.items():
                with self.subTest(row.id, lost=name), fast_backoff():
                    result, requests = self.play(row, *script)
                    want = nca.UnknownOutcomeError if group(row) == "non_repeatable" else nca.TransportError
                    self.assertIs(type(result), want, f"{row.id} / {name}: {result!r}")
                    self.assertEqual(len(requests), 5)
                    self.assert_keys(row, requests)

    def test_pyft_011_five_504_answers_carry_the_daemons_answer_into_unknown_outcome_error(self) -> None:
        """PYFT-011*: the daemon itself said the outcome is unknown, five times: a non-repeatable write raises
        ``UnknownOutcomeError`` with that answer's code, message, request id and status; every other kind
        ``TransportError``; 5 requests."""
        for row in SAMPLE:
            with self.subTest(row.id), fast_backoff():
                result, requests = self.play(row, closing(unknown_outcome("proposal lost at the leader", request_id="req_lost")))
                self.assertEqual(len(requests), 5)
                if group(row) == "non_repeatable":
                    self.assertIs(type(result), nca.UnknownOutcomeError, f"{row.id}: {result!r}")
                    self.assertEqual((result.code, result.message, result.request_id, result.status),
                                     ("unknown_outcome", "proposal lost at the leader", "req_lost", 504))
                else:
                    self.assertIs(type(result), nca.TransportError, f"{row.id}: {result!r}")
                    self.assertEqual(result.request_id, "req_lost", "the last answer's request id is kept")

    def test_pyft_011_a_mix_that_is_not_all_503_is_never_unavailable_error(self) -> None:
        """PYFT-011*: four 503 answers and then a lost answer (the write may have happened) is ``UnknownOutcomeError`` for a
        non-repeatable write and ``TransportError`` for the rest; four refused attempts then a 503 (nothing reached
        the proposal) is ``TransportError`` for every kind."""
        for row in SAMPLE:
            with self.subTest(row.id, mix="503 x4 then lost"), fast_backoff():
                script = [closing(unavailable())] * 4 + [Drop()]
                result, requests = self.play(row, *script)
                want = nca.UnknownOutcomeError if group(row) == "non_repeatable" else nca.TransportError
                self.assertIs(type(result), want, f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 5)
            with self.subTest(row.id, mix="refused x4 then lost"), fast_backoff():
                result, requests = self.play(row, Drop(), refuse=(True,) * 4)
                want = nca.UnknownOutcomeError if group(row) == "non_repeatable" else nca.TransportError
                self.assertIs(type(result), want, f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 1)
            with self.subTest(row.id, mix="refused x4 then 503"), fast_backoff():
                result, requests = self.play(row, closing(unavailable()), refuse=(True,) * 4)
                self.assertIs(type(result), nca.TransportError, f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 1)

    def test_pyft_011_five_timeouts_follow_the_same_table(self) -> None:
        """PYFT-011*, PYFT-002: every attempt is sent in full and never answered (``timeout=0.3``): the class of the table
        (``UnknownOutcomeError`` only for a non-repeatable write), at most 5 attempts, within 5 x timeout + 2 s."""
        client = self.cluster(timeout=0.3)
        call(client, "GET", "/v2/warm")

        def one(row: Row) -> tuple[Any, int, float]:
            self.fake.on(row.method, row.path, Hang())
            started = time.monotonic()
            try:
                result: Any = row.call(client)
            except Exception as caught:  # noqa: BLE001
                result = caught
            return result, len(self.fake.api_requests(method=row.method, path=row.path)), time.monotonic() - started

        with fast_backoff():
            outcomes = run_parallel(one, SAMPLE, workers=14)
        for row, outcome in zip(SAMPLE, outcomes):
            with self.subTest(row.id):
                self.assertNotIsInstance(outcome, BaseException, outcome)
                result, count, elapsed = outcome
                want = nca.UnknownOutcomeError if group(row) == "non_repeatable" else nca.TransportError
                self.assertIs(type(result), want, f"{row.id}: {result!r}")
                self.assertTrue(1 <= count <= 5, count)
                self.assertLess(elapsed, 5 * 0.3 + 2.0)

    def test_pyft_002_the_five_minute_cap_ends_a_call_whose_attempts_would_be_longer(self) -> None:
        """PYFT-002: with a 30 s attempt timeout and the five minute cap lowered to 1.5 s, a silent daemon ends the call at
        the cap (not after the first 30 s attempt): ``TransportError`` or ``UnknownOutcomeError`` after one request."""
        for row in (BY_ID["apps.get"], BY_ID["images.resolve"], BY_ID["apps.stop"], BY_ID["apps.restart"]):
            with self.subTest(row.id), mock.patch.object(_transport, "BUDGET_SECONDS", 1.5):
                started = time.monotonic()
                result, requests = self.play(row, Hang())
                elapsed = time.monotonic() - started
                want = nca.UnknownOutcomeError if group(row) == "non_repeatable" else nca.TransportError
                self.assertIs(type(result), want, f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 1)
                self.assertTrue(1.3 <= elapsed <= 3.0, elapsed)

    def test_negative_control_a_table_that_ignored_the_write_class_would_fail_these_expectations(self) -> None:
        """The same script (five dropped answers) must give different classes for a read and for a non-repeatable write."""
        with fast_backoff():
            read, _ = self.play(BY_ID["images.resolve"], Drop())
            write, _ = self.play(BY_ID["apps.restart"], Drop())
        self.assertIsNot(type(read), type(write))
        self.assertIs(type(read), nca.TransportError)
        self.assertIs(type(write), nca.UnknownOutcomeError)


if __name__ == "__main__":
    unittest.main()
