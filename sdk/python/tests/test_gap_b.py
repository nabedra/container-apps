"""Gap tests of the SDK rubric, slice B: the pass criteria no earlier test shows.

Records (all launch blockers): PYCOR-029..PYCOR-040, PYEDGE-001/004/005/009/013, PYFT-001/003/004/011/012/013,
PYSEC-001/003/004/006/009/010/011. The map of every criterion to the test that shows it is
``/home/dev/nca110/notes/coverage/u9-sdk-b.md``; the criteria that need a real cluster are in
``live/test_gap_b_live.py``.

Every test goes through the public SDK against a fake endpoint that speaks the wire protocol
(``support/``). Where a record asks for a negative control ("a build that ... fails"), the check is written once as a
function that returns the problems it finds; the test asserts that the real SDK has none and that a deliberately broken
build (a ``mutant_*`` context manager, which patches one behaviour of the SDK for the duration of the ``with`` block)
has some. A mutant is a model of the broken build named by the record, not a test of a private helper.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import contextlib
import decimal
import gc
import inspect
import itertools
import json
import logging
import os
import re
import socket
import ssl
import sys
import threading
import time
import types
import unittest
import uuid
import warnings
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterator
from unittest import mock
from urllib.parse import urlsplit

import nabedra_container_apps as nca
from nabedra_container_apps import Cluster, _apps, _key, _machines, _tokens, _transport, _usage, specs
from nabedra_container_apps import status as status_module
from support import (
    AuditRecorder, Cut, Drop, FakeCase, FakeCluster, FakeDaemon, Gate, Hang, PlainHttpServer, Reply, Stream, error,
    exception_text, fast_backoff, leaks, make_key, ok, pki, run_parallel, unavailable, unknown_outcome,
)
from support import fixtures as fx
from support.wire_table import ROWS, Row, by_kind

Transport = _transport.Transport
CLUSTER_MODULE = sys.modules["nabedra_container_apps.cluster"]
MACHINE_ID = "00000000000000a1"


# ── the broken builds the records name (negative controls) ──────────────────────────────────────


@contextlib.contextmanager
def mutant_key_per_attempt() -> Iterator[None]:
    """PYFT-003, PYFT-013: a new ``Idempotency-Key`` for every attempt of a write."""
    original = Transport._head

    def head(self: Any, method: str, target: str, payload: Any, key: Any, if_match: Any, stream: Any) -> bytes:
        return original(self, method, target, payload, None if key is None else uuid.uuid4().hex, if_match, stream)

    with mock.patch.object(Transport, "_head", head):
        yield


@contextlib.contextmanager
def mutant_key_on_every_post() -> Iterator[None]:
    """PYFT-003: a key on every POST, the four read POSTs (``images.resolve``...) included."""
    original = Transport._head

    def head(self: Any, method: str, target: str, payload: Any, key: Any, if_match: Any, stream: Any) -> bytes:
        if key is None and method == "POST":
            key = uuid.uuid4().hex
        return original(self, method, target, payload, key, if_match, stream)

    with mock.patch.object(Transport, "_head", head):
        yield


@contextlib.contextmanager
def mutant_retry_on_conflict() -> Iterator[None]:
    """PYFT-004: a ``409 conflict`` is treated as retryable (the request goes out again)."""
    original = Transport._attempt

    def attempt(self: Any, *args: Any, **kwargs: Any) -> Any:
        answer = original(self, *args, **kwargs)
        if answer.status == 409:
            answer.status = 503
            answer.body = json.dumps({"error": {"code": "unavailable", "message": "mutant"}}).encode()
        return answer

    with mock.patch.object(Transport, "_attempt", attempt):
        yield


@contextlib.contextmanager
def mutant_last_error_seen() -> Iterator[None]:
    """PYFT-011: the class of a call that ran out of attempts is the one of the last answer or failure seen."""
    attempt_original, call_original = Transport._attempt, Transport._call
    seen = threading.local()

    def attempt(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            answer = attempt_original(self, *args, **kwargs)
        except BaseException:
            seen.last = None
            raise
        seen.last = answer.status
        return answer

    def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        seen.last = None
        try:
            return call_original(self, *args, **kwargs)
        except (nca.TransportError, nca.UnknownOutcomeError) as caught:
            if getattr(seen, "last", None) == 503:
                raise nca.UnavailableError(caught.message, code="unavailable", status=503) from None
            raise

    with mock.patch.object(Transport, "_attempt", attempt), mock.patch.object(Transport, "_call", call):
        yield


@contextlib.contextmanager
def mutant_stays_disconnected() -> Iterator[None]:
    """PYFT-001: after the first failure of a call the client closes itself and never reconnects."""
    original = Transport._call

    def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return original(self, *args, **kwargs)
        except nca.ContainerAppsError:
            self.close()
            raise

    with mock.patch.object(Transport, "_call", call):
        yield


@contextlib.contextmanager
def mutant_reconnects_after_close() -> Iterator[None]:
    """PYEDGE-001: ``close()`` is undone by the next call (a lazy reconnect)."""

    def check_usable(self: Any) -> None:
        self._closed_event.clear()

    with mock.patch.object(Transport, "_check_usable", check_usable):
        yield


@contextlib.contextmanager
def mutant_hostname_check_off() -> Iterator[None]:
    """PYSEC-001: the chain is verified against the key's CA but the host name or IP is not checked."""
    original = _key._tls_context

    def context(cadata: Any) -> ssl.SSLContext:
        ctx = original(cadata)
        ctx.check_hostname = False
        return ctx

    with mock.patch.object(_key, "_tls_context", context):
        yield


@contextlib.contextmanager
def mutant_accepts_http() -> Iterator[None]:
    """PYEDGE-013: ``http://host`` is taken for ``https://host``."""
    original = _transport.parse_endpoint

    def parse(value: Any) -> Any:
        if isinstance(value, str) and value[:7].lower() == "http://":
            value = "https://" + value[len("http://"):]
        return original(value)

    with mock.patch.object(_transport, "parse_endpoint", parse), mock.patch.object(CLUSTER_MODULE, "parse_endpoint", parse):
        yield


@contextlib.contextmanager
def mutant_follows_redirects() -> Iterator[None]:
    """PYSEC-003: a redirect-following opener (it connects to the ``Location`` host)."""
    original = Transport._attempt

    def attempt(self: Any, *args: Any, **kwargs: Any) -> Any:
        answer = original(self, *args, **kwargs)
        location = answer.headers.get("location")
        if 300 <= answer.status < 400 and location:
            target = urlsplit(location)
            try:
                socket.create_connection((target.hostname, target.port), timeout=2).close()
            except OSError:
                pass
        return answer

    with mock.patch.object(Transport, "_attempt", attempt):
        yield


@contextlib.contextmanager
def mutant_headers_in_transport_errors() -> Iterator[None]:
    """PYSEC-004: the request headers (the ``Authorization`` line) are put in the message of every ``TransportError``."""
    original = Transport._call

    def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return original(self, *args, **kwargs)
        except nca.TransportError as caught:
            head = self._head("GET", "/", None, None, None, False).decode("latin-1")
            raise nca.TransportError(f"{caught.message}; request headers: {head}") from None

    with mock.patch.object(Transport, "_call", call):
        yield


@contextlib.contextmanager
def mutant_keeps_last_request_body() -> Iterator[None]:
    """PYSEC-006: the transport keeps the body of the last request it sent."""
    original = Transport._call

    def call(self: Any, method: str, path: str, target: str, payload: Any, *args: Any, **kwargs: Any) -> Any:
        self.__dict__.setdefault("sent_bodies", []).append(payload)
        return original(self, method, path, target, payload, *args, **kwargs)

    with mock.patch.object(Transport, "_call", call):
        yield


@contextlib.contextmanager
def mutant_never_confirms_a_token() -> Iterator[None]:
    """PYCOR-032: the token is created and returned without the second (confirm) request."""

    def issue(transport: Any, path: str, body: Any) -> Any:
        return status_module.Token._from_wire(transport.request("POST", path, dict(body), write="repeatable"))

    with mock.patch.object(_tokens, "issue", issue), mock.patch.object(_machines, "issue", issue):
        yield


@contextlib.contextmanager
def mutant_float_numbers() -> Iterator[None]:
    """PYCOR-030, PYCOR-040: money and counters are read through ``float``."""

    def money(self: Any, name: str) -> Decimal:
        return Decimal(float(self._need(name)))

    def integer(self: Any, name: str) -> int:
        return int(float(self._need(name)))

    with mock.patch.object(status_module._Wire, "money", money), mock.patch.object(status_module._Wire, "integer", integer):
        yield


@contextlib.contextmanager
def mutant_unavailable_gives_an_empty_list() -> Iterator[None]:
    """PYCOR-033: ``usage.query`` answers ``[]`` when the cluster says it is unavailable."""
    original = _usage.UsageCollection.query

    def query(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return original(self, *args, **kwargs)
        except nca.UnavailableError:
            return []

    with mock.patch.object(_usage.UsageCollection, "query", query):
        yield


@contextlib.contextmanager
def mutant_costs_with_prices_also_deploys() -> Iterator[None]:
    """PYCOR-031: ``usage.costs(prices=sheet)`` also stores the sheet."""
    original = _usage.UsageCollection.costs

    def costs(self: Any, *args: Any, **kwargs: Any) -> Any:
        rows = original(self, *args, **kwargs)
        if kwargs.get("prices") is not None:
            self._transport.request("PUT", "/v2/prices", kwargs["prices"].to_dict(), write="repeatable")
        return rows

    with mock.patch.object(_usage.UsageCollection, "costs", costs):
        yield


@contextlib.contextmanager
def mutant_drops_max_age() -> Iterator[None]:
    """PYCOR-039: the ``max_age`` of a custom metric rule is left out of the declaration."""
    original = specs.Metric.to_dict

    def to_dict(self: Any) -> Any:
        data = original(self)
        data.pop("max_age", None)
        return data

    with mock.patch.object(specs.Metric, "to_dict", to_dict):
        yield


@contextlib.contextmanager
def mutant_drops_expected_revision() -> Iterator[None]:
    """PYEDGE-005: ``expected_revision`` is not sent."""
    original = Transport._head

    def head(self: Any, method: str, target: str, payload: Any, key: Any, if_match: Any, stream: Any) -> bytes:
        return original(self, method, target, payload, key, None, stream)

    with mock.patch.object(Transport, "_head", head):
        yield


@contextlib.contextmanager
def mutant_not_found_gives_none() -> Iterator[None]:
    """PYEDGE-009: a ``404`` is answered with an empty result instead of ``NotFoundError``."""
    original = Transport.exchange

    def exchange(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return original(self, *args, **kwargs)
        except nca.NotFoundError:
            return _transport.Response(200, {}, None, None)

    with mock.patch.object(Transport, "exchange", exchange):
        yield


@contextlib.contextmanager
def mutant_no_local_id_check() -> Iterator[None]:
    """PYEDGE-004: the local check of app ids is removed (the id is percent-encoded and sent)."""
    with mock.patch.object(_apps, "check_dns_id", lambda value, path: value):
        yield


@contextlib.contextmanager
def mutant_close_also_stops_the_app() -> Iterator[None]:
    """PYFT-012: ``close()`` also sends ``apps.stop``."""
    original = Transport.close

    def close(self: Any) -> None:
        if not self.closed:
            try:
                self.request("POST", "/v2/apps/web:stop", {}, write="repeatable")
            except nca.ContainerAppsError:
                pass
        original(self)

    with mock.patch.object(Transport, "close", close):
        yield


@contextlib.contextmanager
def mutant_skips_the_cluster_id_comparison(client: Any, reported: str) -> Iterator[None]:
    """PYSEC-009: the comparison of the cluster id with the key's is skipped (the key is made to claim ``reported``)."""
    key = client._transport._key
    saved = key.cluster_id
    key.cluster_id = reported
    try:
        yield
    finally:
        key.cluster_id = saved


# ── a TCP forwarder: a controller that can stop and come back on the same port ─────────────────────


class Forwarder:
    """Forwards TCP connections from a fixed loopback port to ``upstream``. ``stop()`` closes the listener and every
    connection in flight (the controller the client is attached to stops: new connections are refused by the kernel);
    ``start()`` listens again on the same port (it came back)."""

    def __init__(self, upstream: tuple[str, int]) -> None:
        self.upstream = upstream
        self.port = 0
        self.connections = 0
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._pipes: list[socket.socket] = []
        self._lock = threading.Lock()

    @property
    def endpoint(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def start(self) -> None:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(64)
        listener.settimeout(0.05)
        self.port = listener.getsockname()[1]
        self._listener = listener
        self._thread = threading.Thread(target=self._accept, args=(listener,), daemon=True)
        self._thread.start()

    def _accept(self, listener: socket.socket) -> None:
        while self._listener is listener:
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            threading.Thread(target=self._pipe, args=(client,), daemon=True).start()
        listener.close()

    def _pipe(self, client: socket.socket) -> None:
        try:
            upstream = socket.create_connection(self.upstream, timeout=5)
        except OSError:
            client.close()
            return
        with self._lock:
            self._pipes += [client, upstream]

        def pump(source: socket.socket, sink: socket.socket) -> None:
            try:
                while True:
                    data = source.recv(65536)
                    if not data:
                        break
                    sink.sendall(data)
            except OSError:
                pass
            finally:
                for sock in (source, sink):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
        pump(upstream, client)

    def stop(self) -> None:
        self._listener = None
        if self._thread is not None:
            self._thread.join(2)
        with self._lock:
            pipes, self._pipes = self._pipes, []
        for sock in pipes:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


def web_app(app_id: str = "web", **kw: Any) -> nca.App:
    return nca.App(app_id, pod_spec=nca.PodSpec(image="ghcr.io/acme/web:1.0", memory="512Mi"), **kw)


def event(i: int) -> dict[str, Any]:
    return {"id": i, "cursor": i, "type": "app.created", "timestamp": 1700000000000 + i, "cluster_id": fx.CLUSTER_STATUS["id"],
            "app_id": "web", "machine_id": None, "data": {"n": i}}


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYFT-001: leader loss needs no client reconfiguration
# ═════════════════════════════════════════════════════════════════════════════════════════════


class Election:
    """The follower a client is attached to: reads are answered from its own state throughout; a write is proposed to the
    leader, so while there is none it answers ``503 unavailable``; once a leader exists the write succeeds and
    ``leader_id`` names it."""

    OLD, NEW = "00000000000000a1", "00000000000000a2"

    def __init__(self, fake: FakeCluster, failing_writes: int) -> None:
        self.fail_left = failing_writes
        self.leader = self.OLD
        self.lock = threading.Lock()
        fake.on("GET", "/v2/cluster/status", lambda request: ok(dict(fx.CLUSTER_STATUS, leader_id=self.leader)))
        fake.on("GET", "/v2/apps", ok(fx.page(fx.APP_DOC)))
        fake.on("PUT", "/v2/secrets/db-password", self.write)

    def write(self, request: Any) -> Any:
        with self.lock:
            if self.fail_left > 0:
                self.fail_left -= 1
                return unavailable("no leader: an election is in progress", request_id="req_election")
            self.leader = self.NEW
        return ok(fx.SECRET)


class LeaderLossTests(FakeCase):
    def timed(self, call: Callable[[], Any]) -> float:
        started = time.monotonic()
        call()
        return time.monotonic() - started

    def ten_calls_are_fast(self, client: Any) -> list[str]:
        problems = []
        runs = [lambda: client.apps.list(), lambda: client.status(), lambda: client.secrets.set("db-password", "v"),
                lambda: client.apps.list(), lambda: client.status()] * 2
        for index, run in enumerate(runs):
            try:
                seconds = self.timed(run)
            except Exception as caught:  # noqa: BLE001 - a problem, not a crash
                problems.append(f"call {index + 1} of 10 after the election raised {caught!r}")
                continue
            if seconds >= 2.0:
                problems.append(f"call {index + 1} of 10 after the election took {seconds:.1f} s")
        return problems

    def election_outlasting_the_budget(self) -> list[str]:
        """An election longer than the retry budget, then a new leader: the write raises exactly ``UnavailableError``
        (the controller answers, so never ``TransportError``), the next call succeeds on the same client, and so do the
        10 calls after it."""
        problems: list[str] = []
        election = Election(self.fake, failing_writes=5)
        client = self.cluster()
        client.status()
        try:
            with fast_backoff():
                client.secrets.set("db-password", "v")
        except nca.UnavailableError as caught:
            if type(caught) is not nca.UnavailableError or caught.request_id != "req_election":
                problems.append(f"the exhausted election raised {caught!r}")
        except Exception as caught:  # noqa: BLE001
            problems.append(f"the exhausted election raised {type(caught).__name__}, not UnavailableError")
        else:
            problems.append("the write succeeded although the election outlasted the budget")
        try:
            client.apps.list()
        except Exception as caught:  # noqa: BLE001
            problems.append(f"apps.list raised {caught!r} right after the election")
        try:
            client.secrets.set("db-password", "v")
            if client.status().leader_id != Election.NEW:
                problems.append("leader_id did not change to the new leader")
        except Exception as caught:  # noqa: BLE001
            problems.append(f"the next call after the election raised {type(caught).__name__}: {caught}")
        return problems + self.ten_calls_are_fast(client)

    def test_pyft_001_a_write_during_an_election_succeeds_transparently_with_the_same_key(self) -> None:
        """PYFT-001: attached to a follower, reads work throughout an election, the write is retried (same key, unpatched
        back-off) and succeeds without an exception once there is a leader, ``leader_id`` changes with no argument,
        endpoint or reconnection from the caller, and the 10 calls after it each take under 2 s."""
        election = Election(self.fake, failing_writes=2)
        client = self.cluster()
        self.assertEqual(client.status().leader_id, Election.OLD)
        reads_failed: list[BaseException] = []
        stop = threading.Event()

        def read_throughout() -> None:
            while not stop.is_set():
                try:
                    if len(client.apps.list()) != 1:
                        reads_failed.append(AssertionError("apps.list changed"))
                except BaseException as caught:  # noqa: BLE001
                    reads_failed.append(caught)
                time.sleep(0.05)

        reader = threading.Thread(target=read_throughout, daemon=True)
        reader.start()
        started = time.monotonic()
        info = client.secrets.set("db-password", "value")
        elapsed = time.monotonic() - started
        stop.set()
        reader.join(3)
        self.assertEqual((info.name, info.version), ("db-password", 3))
        self.assertLess(elapsed, 35, "within 35 s of the election starting")
        self.assertEqual(reads_failed, [], "apps.list worked throughout")
        writes = self.fake.api_requests(method="PUT", path="/v2/secrets/db-password")
        self.assertEqual(len(writes), 3, "two copies answered unavailable, the third succeeded")
        self.assertEqual(len({r.key for r in writes}), 1)
        self.assertTrue(writes[0].key)
        self.assertEqual(election.leader, Election.NEW)
        self.assertEqual(client.status().leader_id, Election.NEW)
        self.assertNotEqual(Election.OLD, client.status().leader_id)
        self.assertEqual(self.ten_calls_are_fast(client), [])

    def test_pyft_001_an_election_longer_than_the_budget_is_unavailable_error_and_the_next_call_succeeds(self) -> None:
        self.assertEqual(self.election_outlasting_the_budget(), [])

    def test_pyft_001_stopping_the_attached_controller_is_transport_error_within_the_timeout_and_recovers(self) -> None:
        """PYFT-001: when the controller the client is attached to stops (the port refuses connections), calls raise
        ``TransportError`` within the per-request timeout plus 5 s (they do not hang), the SDK has no failover, and the
        first call after the controller returns succeeds on the same ``Cluster``."""
        self.fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        forwarder = Forwarder(("127.0.0.1", self.fake.port))
        forwarder.start()
        self.addCleanup(forwarder.stop)
        client = Cluster(forwarder.endpoint, api_key=self.fake.api_key.text)  # the default 30 s per-request timeout
        self.addCleanup(client.close)
        self.assertEqual(client.status().id, fx.CLUSTER_STATUS["id"])
        forwarder.stop()
        started = time.monotonic()
        with self.assertRaises(nca.TransportError) as raised:
            client.status()
        self.assertLess(time.monotonic() - started, 30 + 5, "a stopped controller does not make the call hang")
        self.assertIs(type(raised.exception), nca.TransportError)
        self.assertEqual(leaks(exception_text(raised.exception), self.fake.api_key.leak_markers), [])
        forwarder.start()
        self.assertEqual(client.status().id, fx.CLUSTER_STATUS["id"], "the first call after the restart succeeds")
        self.assertGreaterEqual(forwarder.connections, 2, "a new connection through the restarted controller")

    def test_pyft_001_negative_control_a_client_that_stays_disconnected_fails_the_ten_call_check(self) -> None:
        """A build that closes itself after the first failure passes none of the checks above: the call after the
        election raises ``TransportError`` (the client is closed)."""
        with mutant_stays_disconnected():
            problems = self.election_outlasting_the_budget()
        self.assertTrue(problems, "the stay-disconnected build must be caught")
        self.assertTrue(any("closed" in p or "TransportError" in p for p in problems), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYFT-003: resends of a write keep its key; a read carries none
# ═════════════════════════════════════════════════════════════════════════════════════════════

FOURTEEN = ["cluster.deploy", "apps.remove", "apps.rollback", "apps.restart", "apps.stop", "secrets.set", "secrets.rotate",
            "tokens.create", "machines.invite", "crons.runs.trigger", "crons.pause", "machines.drain", "registries.set",
            "connections.deploy"]
ROW_BY_ID = {row.id: row for row in ROWS}


def lossy(row_status: int, response: Any) -> tuple[Any, ...]:
    """The script of PYFT-003: the connection closed after the request was read, then ``unknown_outcome``, then
    ``unavailable``, then the answer."""
    return Drop(), unknown_outcome(), unavailable(), Reply(row_status, response)


class RetryKeyTests(FakeCase):
    def rows_problems(self, rows: list[Row]) -> list[str]:
        """Every row under the faulty script: 4 requests; a write's four carry one key and two calls never share one; a
        read's four carry none; no key shows in a result."""
        client = self.cluster()
        problems: list[str] = []
        for row in rows:
            sent: list[list[Any]] = []
            for _ in range(2 if row.kind != "read" else 1):
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, *lossy(row.status, row.response))
                try:
                    with fast_backoff():
                        result = row.call(client)
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{row.id}: raised {type(caught).__name__}: {caught}")
                    break
                requests = self.fake.api_requests(path=row.path)
                sent.append(requests)
                if len(requests) != 4:
                    problems.append(f"{row.id}: {len(requests)} requests, not 4")
                if row.kind == "read":
                    if any(r.key is not None for r in requests):
                        problems.append(f"{row.id}: a read carried an Idempotency-Key")
                else:
                    if len({r.key for r in requests}) != 1 or not requests[0].key:
                        problems.append(f"{row.id}: the attempts of one call carry {[r.key for r in requests]}")
                    elif requests[0].key in repr(result):
                        problems.append(f"{row.id}: the key shows in the result")
            if len(sent) == 2 and sent[0] and sent[1] and {r.key for r in sent[0]} & {r.key for r in sent[1]}:
                problems.append(f"{row.id}: two calls with identical arguments share a key")
        return problems

    def two_step_problems(self) -> list[str]:
        """``tokens.create``, ``machines.invite`` and ``machines.drain`` (several requests per call) under the same
        script: each request has its own key, stable across its own retries, and no two calls share one."""
        client = self.cluster()
        problems: list[str] = []
        plans = [
            ("tokens.create", lambda: client.tokens.create(scope="read"), [("/v2/tokens", 201, fx.TOKEN_ADMIN),
                                                                         ("/v2/tokens/4b1d0c9e7a21:confirm", 200, {})]),
            ("machines.invite", lambda: client.machines.invite(), [("/v2/machines:invite", 201, fx.TOKEN_JOIN),
                                                                  ("/v2/tokens/4b1d0c9e7a22:confirm", 200, {})]),
            ("machines.drain", lambda: client.machines.drain(MACHINE_ID), [(f"/v2/machines/{MACHINE_ID}:drain", 200, {"state": "completed"})]),
        ]
        for label, run, steps in plans:
            all_keys: list[set[str | None]] = []
            for _ in range(2):
                self.fake.requests.clear()
                for path, status, body in steps:
                    self.fake.on("POST", path, *lossy(status, body))
                try:
                    with fast_backoff():
                        run()
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{label}: raised {type(caught).__name__}: {caught}")
                    break
                per_step = []
                for path, _, _ in steps:
                    requests = self.fake.api_requests(path=path)
                    if len(requests) != 4:
                        problems.append(f"{label} {path}: {len(requests)} requests, not 4")
                    keys = {r.key for r in requests}
                    if len(keys) != 1 or None in keys:
                        problems.append(f"{label} {path}: the attempts carry {[r.key for r in requests]}")
                    per_step.append(keys)
                if len(steps) == 2 and per_step[0] == per_step[1]:
                    problems.append(f"{label}: the issue and the confirm share a key")
                all_keys.append(set().union(*per_step))
            if len(all_keys) == 2 and all_keys[0] & all_keys[1]:
                problems.append(f"{label}: two calls share a key")
        return problems

    def test_pyft_003_the_fourteen_write_methods_and_every_other_write_keep_one_key_per_call(self) -> None:
        """PYFT-003*: the exact script of the record (connection closed after the request was read, ``unknown_outcome``,
        ``unavailable``, success) against the 14 write methods named there, through the public SDK, ``tokens.create`` and
        ``machines.invite`` (two requests each) and ``machines.drain`` included; and against every other write row of
        v2.md section 11 (a superset): every attempt of one call carries the same key, no two calls share one, no key shows
        in a result."""
        singles = [ROW_BY_ID[i] for i in FOURTEEN if i in ROW_BY_ID]
        self.assertEqual(sorted(set(FOURTEEN) - {r.id for r in singles}), ["machines.drain", "machines.invite", "tokens.create"])
        writes = by_kind("W", "N")
        self.assertGreaterEqual(len(writes), 35)
        self.assertEqual(self.rows_problems(writes), [])
        self.assertEqual(self.two_step_problems(), [])

    def test_pyft_003_every_read_row_carries_no_key_across_the_same_fault_script(self) -> None:
        """PYFT-003*: every read row of v2.md section 11, the four read ``POST`` calls (``images.resolve``, ``usage.costs``,
        ``registries.test``, ``webhooks.test``) among them: the 4 requests of the faulty script carry no key."""
        reads = by_kind("read")
        self.assertTrue({"images.resolve", "usage.costs", "registries.test", "webhooks.test"} <= {r.id for r in reads})
        self.assertGreaterEqual(len(reads), 40)
        self.assertEqual(self.rows_problems(reads), [])

    def test_pyft_003_a_key_that_fails_every_attempt_is_not_visible_in_the_error(self) -> None:
        """PYFT-003*: keys are never visible to the caller; the error of a call whose attempts all failed carries none."""
        client = self.cluster()
        for row in [r for r in by_kind("W", "N")][:25]:
            with self.subTest(row.id), fast_backoff():
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, unknown_outcome())
                with self.assertRaises(nca.ContainerAppsError) as raised:
                    row.call(client)
                keys = {r.key for r in self.fake.api_requests(path=row.path)}
                self.assertEqual(len(keys), 1)
                self.assertEqual(leaks(exception_text(raised.exception), [k for k in keys if k]), [])

    def test_pyft_003_negative_control_a_key_per_attempt_and_a_key_on_images_resolve_fail(self) -> None:
        """A key generated per attempt fails the write check; a build that adds a key to every POST (``images.resolve``)
        fails the read check."""
        writes = [ROW_BY_ID[i] for i in ("apps.remove", "secrets.set", "apps.restart", "crons.pause", "registries.set")]
        with mutant_key_per_attempt():
            problems = self.rows_problems(writes)
        for row in writes:
            self.assertTrue(any(p.startswith(f"{row.id}: the attempts of one call carry") for p in problems), (row.id, problems))
        with mutant_key_on_every_post():
            problems = self.rows_problems([ROW_BY_ID["images.resolve"], ROW_BY_ID["apps.get"]])
        self.assertEqual([p.split(":")[0] for p in problems], ["images.resolve"])
        self.assertIn("a read carried an Idempotency-Key", problems[0])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYFT-004: writes are resent only when safe
# ═════════════════════════════════════════════════════════════════════════════════════════════

SIX_WRITES = ["apps.deploy.defaults", "apps.remove", "secrets.set", "crons.pause", "apps.rollback", "registries.set"]
NON_RETRYABLE = [(400, "invalid", nca.ValidationError), (409, "conflict", nca.ConflictError),
                 (403, "forbidden", nca.ForbiddenError), (401, "unauthenticated", nca.AuthenticationError),
                 (404, "not_found", nca.NotFoundError), (410, "incompatible_api", nca.UnavailableError)]


class WriteResendTests(FakeCase):
    def non_retryable_problems(self) -> list[str]:
        """6 non-retryable outcomes x 6 write methods: exactly one request, the class of the answer."""
        problems: list[str] = []
        self.fake.check_auth = False  # so that a scripted 401 reaches the route
        for row_id in SIX_WRITES:
            row = ROW_BY_ID[row_id]
            for status, code, cls in NON_RETRYABLE:
                client = self.cluster()  # one client per case: incompatible_api makes a client unusable
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, error(status, code, f"{code} here"))
                try:
                    with fast_backoff():
                        row.call(client)
                except Exception as caught:  # noqa: BLE001
                    if type(caught) is not cls or caught.code != code:
                        problems.append(f"{row_id}/{code}: raised {type(caught).__name__} code {getattr(caught, 'code', None)}")
                else:
                    problems.append(f"{row_id}/{code}: no error")
                sent = len(self.fake.api_requests(path=row.path))
                if sent != 1:
                    problems.append(f"{row_id}/{code}: {sent} requests")
        return problems

    def test_pyft_004_six_non_retryable_outcomes_on_six_write_methods_log_one_request(self) -> None:
        """PYFT-004*: the 5 codes and ``incompatible_api`` on 6 write methods (5 repeatable, ``apps.rollback``
        non-repeatable): exactly 1 request each, with the class the table gives."""
        self.assertEqual(self.non_retryable_problems(), [])

    def test_pyft_004_a_success_is_one_request_and_every_unlucky_outcome_stays_within_five(self) -> None:
        """PYFT-004*: on the same 6 methods a success is 1 request, and a closed connection, ``unknown_outcome`` or
        ``unavailable`` on every attempt is between 2 and 5 requests (never a 6th)."""
        client = self.cluster()
        for row_id in SIX_WRITES:
            row = ROW_BY_ID[row_id]
            with self.subTest(row_id, outcome="success"):
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, Reply(row.status, row.response))
                row.call(client)
                self.assertEqual(len(self.fake.api_requests(path=row.path)), 1)
            for name, script in (("closed", Drop()), ("unknown_outcome", unknown_outcome()), ("unavailable", unavailable())):
                with self.subTest(row_id, outcome=name), fast_backoff():
                    self.fake.requests.clear()
                    self.fake.on(row.method, row.path, script)
                    with self.assertRaises(nca.ContainerAppsError):
                        row.call(client)
                    sent = len(self.fake.api_requests(path=row.path))
                    self.assertTrue(2 <= sent <= 5, f"{sent} requests")
                    self.assertEqual(len({r.key for r in self.fake.api_requests(path=row.path)}), 1)

    def test_pyft_004_a_later_call_after_the_budget_is_a_new_write_with_a_new_key(self) -> None:
        client = self.cluster()
        row = ROW_BY_ID["secrets.set"]
        keys = []
        for _ in range(2):
            self.fake.requests.clear()
            self.fake.on(row.method, row.path, unavailable())
            with fast_backoff(), self.assertRaises(nca.UnavailableError):
                row.call(client)
            keys.append({r.key for r in self.fake.api_requests(path=row.path)})
        self.assertEqual([len(k) for k in keys], [1, 1])
        self.assertFalse(keys[0] & keys[1])

    def test_pyft_004_negative_control_a_build_that_retries_on_conflict_logs_five_requests(self) -> None:
        """PYFT-004: a retry on ``conflict`` makes the 409 cases log 5 requests and fail."""
        with mutant_retry_on_conflict():
            problems = self.non_retryable_problems()
        self.assertTrue(any("/conflict: 5 requests" in p for p in problems), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYFT-011: the class of the error follows what is known about the write
# ═════════════════════════════════════════════════════════════════════════════════════════════

OUTCOMES = ("refuse", "unavailable", "close", "unknown_outcome")
KIND_CALLS: dict[str, tuple[str, str, Callable[[Any], Any]]] = {
    "read": ("GET", "/v2/cluster/status", lambda c: c.status()),
    "repeatable": ("PUT", "/v2/secrets/db-password", lambda c: c.secrets.set("db-password", "v")),
    "non_repeatable": ("POST", "/v2/crons/migrate/runs", lambda c: c.crons.runs.trigger("migrate")),
}
KIND_ANSWER = {"read": fx.CLUSTER_STATUS, "repeatable": fx.SECRET, "non_repeatable": dict(fx.CRON_RUN, id="r-42", cron_id="migrate")}


def rule_class(kind: str, outcomes: list[str]) -> type[BaseException]:
    """v2.md 6.2 written as a rule: all ``unavailable`` is UnavailableError; else a non-repeatable write with an attempt
    that may have reached the cluster (the request was fully sent and no definite answer came, or ``504``) is
    UnknownOutcomeError; else TransportError."""
    if all(o == "unavailable" for o in outcomes):
        return nca.UnavailableError
    if kind == "non_repeatable" and any(o in ("close", "unknown_outcome") for o in outcomes):
        return nca.UnknownOutcomeError
    return nca.TransportError


def play(case: tuple[str, tuple[str, ...]]) -> tuple[type[BaseException] | None, int, int]:
    kind, sequence = case
    outcomes = [sequence[min(i, len(sequence) - 1)] for i in range(5)]
    method, path, run = KIND_CALLS[kind]
    fake = FakeCluster()
    try:
        client = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout="5s")
        try:
            fake.on("GET", "/v2/cluster/status", Reply(200, fx.CLUSTER_STATUS, close=True))
            client.status()  # the handshake, with no pooled connection left behind
            fake.plan_connections(*[o == "refuse" for o in outcomes])
            steps = [{"unavailable": Reply(503, {"error": {"code": "unavailable", "message": "no leader"}}, close=True),
                      "close": Drop(),
                      "unknown_outcome": Reply(504, {"error": {"code": "unknown_outcome", "message": "maybe"}}, close=True)}[o]
                     for o in outcomes if o != "refuse"]
            fake.on(method, path, *(steps or [Reply(200, KIND_ANSWER[kind])]))
            fake.requests.clear()
            try:
                run(client)
                raised: type[BaseException] | None = None
            except BaseException as caught:  # noqa: BLE001
                raised = type(caught)
            return raised, len(fake.api_requests(path=path)), sum(o != "refuse" for o in outcomes)
        finally:
            client.close()
    finally:
        fake.stop()


class ErrorClassTests(FakeCase):
    @staticmethod
    def cases() -> list[tuple[str, tuple[str, ...]]]:
        return [(kind, seq) for kind in KIND_CALLS for n in (1, 2, 3) for seq in itertools.product(OUTCOMES, repeat=n)]

    def matrix_problems(self, cases: list[tuple[str, tuple[str, ...]]]) -> list[str]:
        with fast_backoff():
            results = run_parallel(play, cases, workers=24)
        wrong: list[str] = []
        for (kind, seq), result in zip(cases, results):
            if isinstance(result, BaseException):
                wrong.append(f"{kind} {seq}: the case itself failed: {result!r}")
                continue
            raised, requests, delivered = result
            outcomes = [seq[min(i, len(seq) - 1)] for i in range(5)]
            if raised is not rule_class(kind, outcomes):
                wrong.append(f"{kind} {seq}: raised {raised}, the rule says {rule_class(kind, outcomes)}")
            if requests != delivered:
                wrong.append(f"{kind} {seq}: {requests} requests arrived, {delivered} expected")
        return wrong

    def test_pyft_011_the_252_sequences_through_status_secrets_set_and_runs_trigger(self) -> None:
        """PYFT-011*: 84 sequences of 1 to 3 outcomes (refuse, ``unavailable``, read then close, ``unknown_outcome``; the
        last one repeated for the rest of the 5 attempts) against ``status`` (read), ``secrets.set`` (repeatable) and
        ``crons.runs.trigger`` (non-repeatable), through the public methods: the class raised and the number of requests
        that arrived match the rule in all 252 cases."""
        cases = self.cases()
        self.assertEqual(len(cases), 252)
        self.assertEqual(self.matrix_problems(cases), [])

    def test_pyft_011_negative_control_raising_the_last_error_seen_fails_read_then_close_then_unavailable(self) -> None:
        sample = [(kind, ("close", "unavailable")) for kind in KIND_CALLS] + [(kind, ("unknown_outcome", "unavailable")) for kind in KIND_CALLS]
        self.assertEqual(self.matrix_problems(sample), [])
        with mutant_last_error_seen():
            problems = self.matrix_problems(sample)
        self.assertTrue(any("non_repeatable ('close', 'unavailable')" in p for p in problems), problems)

    def test_pyft_011_the_multi_request_methods_follow_the_same_table(self) -> None:
        """PYFT-011*: ``tokens.create``, ``machines.invite`` and ``machines.drain`` (repeatable writes) raise
        ``TransportError`` when the request was read and the answer lost on every attempt and when the daemon answered
        ``504 unknown_outcome`` on every attempt, and ``UnavailableError`` when every attempt got ``503``."""
        client = self.cluster()
        plans = {"tokens.create": ("/v2/tokens", lambda: client.tokens.create(scope="read")),
                 "machines.invite": ("/v2/machines:invite", lambda: client.machines.invite()),
                 "machines.drain": (f"/v2/machines/{MACHINE_ID}:drain", lambda: client.machines.drain(MACHINE_ID))}
        for label, (path, run) in plans.items():
            for name, script, cls in (("closed", Drop(), nca.TransportError), ("504", unknown_outcome(), nca.TransportError),
                                      ("503", unavailable(), nca.UnavailableError)):
                with self.subTest(label, outcome=name), fast_backoff():
                    self.fake.requests.clear()
                    self.fake.on("POST", path, script)
                    with self.assertRaises(cls) as raised:
                        run()
                    self.assertIs(type(raised.exception), cls)
                    self.assertTrue(2 <= len(self.fake.api_requests(path=path)) <= 5)
                    self.assertEqual([r.path for r in self.fake.api_requests() if r.path.endswith(":confirm")], [])

    def test_pyft_011_every_non_repeatable_and_repeatable_method_under_read_then_close_and_504(self) -> None:
        """PYFT-011*: the 4 non-repeatable methods under ``Drop`` on every attempt raise ``UnknownOutcomeError``, and with
        ``504 unknown_outcome`` on every attempt ``UnknownOutcomeError`` with ``status`` 504 and the daemon's message;
        the 20 or more repeatable ones and the reads raise ``TransportError`` in both cases."""
        client = self.cluster()
        non_repeatable = by_kind("N")
        repeatable = by_kind("W")
        self.assertEqual(len(non_repeatable), 4)
        self.assertGreaterEqual(len(repeatable), 20)
        for row in ROWS:
            for name, script in (("closed", Drop()), ("504", unknown_outcome("the daemon's own message"))):
                with self.subTest(row.id, outcome=name), fast_backoff():
                    self.fake.on(row.method, row.path, script)
                    with self.assertRaises(nca.ContainerAppsError) as raised:
                        row.call(client)
                    if row.kind == "N":
                        self.assertIs(type(raised.exception), nca.UnknownOutcomeError)
                        if name == "504":
                            self.assertEqual((raised.exception.status, raised.exception.message), (504, "the daemon's own message"))
                    else:
                        self.assertIs(type(raised.exception), nca.TransportError)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYFT-013: a lost answer yields one effect and the original result (tokens and invites)
# ═════════════════════════════════════════════════════════════════════════════════════════════


class LostTokenAnswerTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    ISSUERS = (("tokens.create", "/v2/tokens", lambda c: c.tokens.create(scope="read")),
               ("machines.invite", "/v2/machines:invite", lambda c: c.machines.invite()))

    def dropped_once_problems(self) -> list[str]:
        """10 runs of each issuer with the answer to the issue request dropped once: the original token is returned, one
        token minted and one listed (``tokens.list`` is a read of the daemon's active tokens)."""
        problems = []
        for label, path, run in self.ISSUERS:
            for number in range(10):
                before = (self.daemon.effects["token"], len(self.daemon.active_tokens()))
                self.daemon.lose_answers("POST", re.escape(path), 1)
                try:
                    with fast_backoff():
                        token = run(self.client)
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{label} #{number}: raised {type(caught).__name__}")
                    continue
                minted = self.daemon.effects["token"] - before[0]
                listed = len(self.daemon.active_tokens()) - before[1]
                if (minted, listed) != (1, 1):
                    problems.append(f"{label} #{number}: {minted} tokens minted, {listed} listed")
                if self.daemon.tokens.get(token.id, {}).get("active") is not True:
                    problems.append(f"{label} #{number}: the returned token {token.id} is not the active one")
        return problems

    def test_pyft_013_with_the_issue_answer_dropped_once_one_token_exists_for_tokens_create_and_invite(self) -> None:
        self.assertEqual(self.dropped_once_problems(), [])

    def test_pyft_013_with_the_issue_answer_dropped_on_every_attempt_at_most_one_token_is_minted_per_call(self) -> None:
        """PYFT-013*, PYFT-011*: 10 runs of each issuer with the answer lost on all 5 attempts: ``TransportError`` (a
        repeatable write), exactly one token minted by that call (never 2: the 5 copies carry one key), no confirm sent,
        so nothing is usable and nothing needs cleaning up by the caller."""
        for label, path, run in self.ISSUERS:
            for number in range(10):
                with self.subTest(label, run=number):
                    before = (self.daemon.effects["token"], len(self.daemon.active_tokens()))
                    self.daemon.lose_answers("POST", re.escape(path), 5)
                    with fast_backoff(), self.assertRaises(nca.TransportError) as raised:
                        run(self.client)
                    self.assertIs(type(raised.exception), nca.TransportError)
                    self.assertEqual(self.daemon.effects["token"] - before[0], 1)
                    self.assertEqual(len(self.daemon.active_tokens()), before[1])
                    self.assertEqual(len({r.key for r in self.fake.api_requests(path=path)[-5:]}), 1)

    def test_pyft_013_negative_control_a_key_per_attempt_mints_two_tokens(self) -> None:
        with mutant_key_per_attempt():
            problems = self.dropped_once_problems()
        self.assertTrue(any("2 tokens minted" in p for p in problems), problems[:3])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYCOR-032: an issued token is confirmed only after its value arrived
# ═════════════════════════════════════════════════════════════════════════════════════════════


class IssueCutTests(FakeCase):
    CUTS = ("head", "mid_body", "before_terminator")

    def setUp(self) -> None:
        super().setUp()
        self.token_key = make_key(pki().ca1.pem, cluster_id=self.fake.cluster_id)
        self.cut: str | None = None
        self.confirmed: list[str] = []
        body = {"id": "4b1d0c9e7a21", "scope": "read", "value": self.token_key.text, "bootstrap": None,
                "expires_at": None, "uses_left": None}
        raw = json.dumps(body).encode()
        reply = Reply(201, chunks=[raw[:20], raw[20:60], raw[60:]])
        self.fake.on("POST", "/v2/tokens", lambda request: Cut(reply, self.cut) if self.cut else reply)

        def confirm(request: Any) -> Any:
            self.confirmed.append(request.path)
            self.fake.accepted_keys.add(self.token_key.text)  # the value works only once confirmed
            return ok({"id": "4b1d0c9e7a21", "active": True})

        self.fake.on("POST", "/v2/tokens/4b1d0c9e7a21:confirm", confirm)
        self.fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        join = dict(fx.TOKEN_JOIN)
        raw_join = json.dumps(join).encode()
        reply_join = Reply(201, chunks=[raw_join[:25], raw_join[25:]])
        self.fake.on("POST", "/v2/machines:invite", lambda request: Cut(reply_join, self.cut) if self.cut else reply_join)
        self.fake.on("POST", "/v2/tokens/4b1d0c9e7a22:confirm", confirm)

    def cut_problems(self) -> list[str]:
        problems: list[str] = []
        client = self.cluster()
        for at in self.CUTS:
            for label, run in (("tokens.create", lambda: client.tokens.create(scope="read")),
                               ("machines.invite", lambda: client.machines.invite())):
                self.confirmed.clear()
                self.cut = at
                try:
                    with fast_backoff():
                        run()
                except nca.TransportError as caught:
                    if type(caught) is not nca.TransportError:
                        problems.append(f"{label} cut at {at}: {type(caught).__name__}")
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{label} cut at {at}: raised {type(caught).__name__}, not TransportError")
                else:
                    problems.append(f"{label} cut at {at}: returned a token")
                if self.confirmed:
                    problems.append(f"{label} cut at {at}: a confirm was sent for a value that never arrived")
                self.cut = None
                try:
                    token = run()
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{label} after the cut at {at}: the second call raised {type(caught).__name__}")
                    continue
                if label == "tokens.create":
                    try:
                        with Cluster(self.fake.endpoint, api_key=token.value) as other:
                            other.status()
                    except nca.ContainerAppsError as caught:
                        problems.append(f"{label} cut at {at}: the returned value is not usable as api_key ({type(caught).__name__})")
                    self.fake.accepted_keys.discard(self.token_key.text)
                if len(self.confirmed) != 1 or not self.confirmed[0].endswith(f"{token.id}:confirm"):
                    problems.append(f"{label} cut at {at}: confirms {self.confirmed} for token {token.id}")
        return problems

    def test_pycor_032_the_issue_answer_cut_at_three_points_gives_transport_error_no_confirm_and_a_usable_second_call(self) -> None:
        """PYCOR-032*: the answer to the issue request cut with only the headers sent, half the body sent, and the whole
        body but not the final chunk, on every attempt: exactly ``TransportError`` (never ``UnknownOutcomeError``), 0 confirm
        requests; the second call returns a ``Token`` (confirm sent once, naming its id) whose ``value`` works as
        ``api_key``. For ``tokens.create`` and ``machines.invite``."""
        self.assertEqual(self.cut_problems(), [])

    def test_pycor_032_the_confirm_follows_the_issue_answer_and_names_the_token(self) -> None:
        client = self.cluster()
        token = client.tokens.create(scope="read")
        order = [r.path for r in self.fake.api_requests()]
        self.assertEqual(order, ["/v2/tokens", "/v2/tokens/4b1d0c9e7a21:confirm"])
        self.assertEqual((token.id, token.scope, token.value, token.bootstrap, token.expires_at, token.uses_left),
                         ("4b1d0c9e7a21", "read", self.token_key.text, None, None, None))
        joined = client.machines.invite()
        self.assertEqual((joined.id, joined.scope, joined.uses_left, joined.expires_at is not None),
                         ("4b1d0c9e7a22", "join-as-worker", 3, True))
        self.assertTrue(joined.bootstrap)
        self.fake.on("GET", "/v2/tokens", ok(fx.page(fx.TOKEN_LISTED)))
        listed = client.tokens.list()
        self.assertEqual([(t.value, t.bootstrap) for t in listed], [(None, None)])

    def test_pycor_032_negative_control_a_build_that_never_confirms_returns_tokens_that_fail_as_api_key(self) -> None:
        with mutant_never_confirms_a_token():
            problems = self.cut_problems()
        self.assertTrue(any("not usable as api_key" in p for p in problems), problems)
        self.assertTrue(any("confirms [] for token" in p for p in problems), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYCOR-033: unsupported features are UnavailableError and never ignored
# ═════════════════════════════════════════════════════════════════════════════════════════════

AUTOSCALED = nca.App("web", pod_spec=nca.PodSpec(image="ghcr.io/acme/web:1.0", memory="512Mi"),
                     scale=nca.Autoscale(min=1, max=4, rules=[nca.Metric.custom("queue_depth", target=100, source="external", max_age="20s")],
                                         scale_up_cooldown="5s", scale_down_cooldown="10s"))
THIRTEEN = ["apps.deploy", "apps.metrics_push", "usage.query", "usage.costs", "prices.get", "prices.deploy", "prices.remove",
            "webhooks.list", "webhooks.get", "webhooks.deploy", "webhooks.remove", "webhooks.test", "webhooks.deliveries"]


class UnsupportedFeatureTests(FakeCase):
    @staticmethod
    def thirteen() -> list[Row]:
        autoscaled = Row("apps.deploy", lambda c: c.apps.deploy(AUTOSCALED), "PUT", "/v2/apps/web", "W", fx.DEPLOYMENT,
                         body=AUTOSCALED.to_dict(), check=lambda r, tc: tc.assertIsInstance(r, nca.Deployment))
        rows = [autoscaled] + [ROW_BY_ID[i] for i in THIRTEEN[1:]]
        return rows

    def unavailable_problems(self) -> list[str]:
        client = self.cluster()
        problems = []
        for row in self.thirteen():
            self.fake.requests.clear()
            self.fake.on(row.method, row.path, unavailable(f"{row.id} is not supported by this cluster", request_id="req_feature"))
            try:
                with fast_backoff():
                    result = row.call(client)
            except nca.UnavailableError as caught:
                if (type(caught), caught.message, caught.request_id) != (nca.UnavailableError, f"{row.id} is not supported by this cluster", "req_feature"):
                    problems.append(f"{row.id}: {caught!r}")
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{row.id}: raised {type(caught).__name__}, not UnavailableError")
            else:
                problems.append(f"{row.id}: returned {result!r}")
            sent = len(self.fake.api_requests(path=row.path))
            if not 1 <= sent <= 5:
                problems.append(f"{row.id}: {sent} attempts")
        return problems

    def test_pycor_033_thirteen_calls_unavailable_with_the_message_and_request_id_and_no_value(self) -> None:
        """PYCOR-033*: ``unavailable`` for each of the 13 calls (the autoscaled deploy, ``metrics_push``, ``usage.query``,
        ``usage.costs``, ``prices.get``/``deploy``/``remove``, the 6 webhook calls): exact ``UnavailableError`` with the
        answer's message and request id, at most 5 attempts, no value returned; the autoscale declaration is sent as
        declared on every attempt (never dropped)."""
        rows = self.thirteen()
        self.assertEqual(len(rows), 13)
        self.assertEqual(self.unavailable_problems(), [])

    def test_pycor_033_the_autoscaled_deploy_carries_its_declaration_on_every_attempt(self) -> None:
        client = self.cluster()
        self.fake.on("PUT", "/v2/apps/web", unavailable("autoscaling is not supported", request_id="req_feature"))
        with fast_backoff(), self.assertRaises(nca.UnavailableError):
            client.apps.deploy(AUTOSCALED)
        bodies = [r.json() for r in self.fake.api_requests(path="/v2/apps/web")]
        self.assertEqual(len(bodies), 5)
        self.assertTrue(all(body["scale"] == AUTOSCALED.to_dict()["scale"] and body["scale"]["max"] == 4 for body in bodies))

    def test_pycor_033_the_same_endpoint_answering_normally_lets_each_of_the_13_calls_succeed(self) -> None:
        """PYCOR-033*: no client-side feature switch: the 13 calls return the answer's value when the cluster serves them."""
        client = self.cluster()
        for row in self.thirteen():
            with self.subTest(row.id):
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, Reply(row.status, row.response))
                result = row.call(client)
                assert row.check is not None
                row.check(result, self)
                self.assertEqual(len(self.fake.api_requests(path=row.path)), 1)

    def test_pycor_033_negative_control_a_build_that_returns_an_empty_list_for_usage_query_fails(self) -> None:
        with mutant_unavailable_gives_an_empty_list():
            problems = self.unavailable_problems()
        self.assertTrue(any(p.startswith("usage.query: returned []") for p in problems), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYSEC-001: TLS is verified against the key's CA and the endpoint's name, with no fallback
# ═════════════════════════════════════════════════════════════════════════════════════════════

BAD_CERTS = ("other_ca", "self_signed", "expired", "wrong_san", "default_store")
LEAF_OF = {"default_store": "other_ca"}  # presented by the server for that case
SETTINGS = ("none", "PYTHONHTTPSVERIFY=0", "SSL_CERT_FILE=wrong CA", "unverified default https context")


@contextlib.contextmanager
def process_setting(setting: str, *, default_store: bool = False) -> Iterator[None]:
    """One of the process-wide settings the record names, optionally with the server's (other) CA installed in the
    process's default store (``SSL_CERT_FILE`` names it, which is how OpenSSL finds the default store on Linux)."""
    ca2 = pki().ca2.cert_path
    env: dict[str, str] = {}
    if setting == "PYTHONHTTPSVERIFY=0":
        env["PYTHONHTTPSVERIFY"] = "0"
    if setting == "SSL_CERT_FILE=wrong CA" or default_store:
        env["SSL_CERT_FILE"] = ca2
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, env))
        if setting == "unverified default https context":
            stack.enter_context(mock.patch.object(ssl, "_create_default_https_context", ssl._create_unverified_context))
        yield


def stdlib_trusts(fake: FakeCluster) -> bool:
    """Would a client that uses the process's default store (as ``ssl.create_default_context`` does) accept this server?"""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((fake.host, fake.port), timeout=3) as raw, ctx.wrap_socket(raw, server_hostname=fake.host):
            return True
    except (ssl.SSLError, OSError):
        return False


class TlsGapTests(FakeCase):
    def fake_for(self, bad: str) -> FakeCluster:
        return self.new_fake(cert=LEAF_OF.get(bad, bad))

    def refused_problems(self, bad: str, setting: str) -> list[str]:
        """The first call to a server presenting ``bad`` is ``TransportError`` and no byte of a request arrived."""
        problems: list[str] = []
        with process_setting(setting, default_store=bad == "default_store"):
            fake = self.fake_for(bad)
            fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
            client = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout=2)
            try:
                client.status()
            except nca.TransportError as caught:
                if type(caught) is not nca.TransportError:
                    problems.append(f"{bad}/{setting}: {type(caught).__name__}")
                if leaks(exception_text(caught), fake.api_key.leak_markers):
                    problems.append(f"{bad}/{setting}: the key is in the error")
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{bad}/{setting}: raised {type(caught).__name__}")
            else:
                problems.append(f"{bad}/{setting}: the call succeeded")
            finally:
                client.close()
            if fake.requests:
                problems.append(f"{bad}/{setting}: {len(fake.requests)} requests arrived (the secret was sent)")
        return problems

    def accepted_problems(self, setting: str) -> list[str]:
        problems = []
        with process_setting(setting):
            for good in ("good", "rotated"):
                fake = self.new_fake(cert=good)
                fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
                client = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout=2)
                try:
                    client.status()
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{good}/{setting}: refused ({type(caught).__name__})")
                finally:
                    client.close()
        return problems

    def test_pysec_001_the_five_bad_certificates_are_refused_and_the_right_ones_accepted_under_each_process_setting(self) -> None:
        """PYSEC-001*: another CA, self-signed, expired, another IP and a CA installed in the default store, each under
        no setting, ``PYTHONHTTPSVERIFY=0``, ``SSL_CERT_FILE`` naming the wrong CA and an unverified default https
        context: ``TransportError`` on the first call with 0 requests received; the right certificate and a rotated leaf of
        the same CA succeed under the same settings."""
        problems: list[str] = []
        for setting in SETTINGS:
            for bad in BAD_CERTS:
                problems += self.refused_problems(bad, setting)
            problems += self.accepted_problems(setting)
        self.assertEqual(problems, [])

    def test_pysec_001_a_ca_in_the_default_store_is_really_trusted_by_the_process_and_still_refused_by_the_sdk(self) -> None:
        """Control: with ``SSL_CERT_FILE`` naming the CA that signed the server's certificate, a client built on the default
        store accepts that server; the SDK, which trusts only the key's CA, refuses it."""
        with process_setting("none", default_store=True):
            fake = self.new_fake(cert="other_ca")
            if not stdlib_trusts(fake):
                self.skipTest("this platform's default store does not follow SSL_CERT_FILE, so a CA cannot be installed there")
        self.assertEqual(self.refused_problems("default_store", "none"), [])

    def swap_problems(self, bad: str, setting: str = "none") -> list[str]:
        """A client that has worked: the server swaps its certificate (existing connections dropped) and the next call and
        the reconnect of a watch both fail verification with nothing received; when the right certificate returns the same
        client works again (nothing was left half-trusted)."""
        problems: list[str] = []
        with process_setting(setting, default_store=bad == "default_store"):
            fake = self.new_fake(cert="good")
            fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
            client = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout=2)
            try:
                client.status()
                before = len(fake.requests)
                fake.set_cert(LEAF_OF.get(bad, bad))
                fake.drop_connections()
                time.sleep(0.2)
                for label, run in (("a call", client.status), ("another call", client.apps.list)):
                    try:
                        run()
                    except nca.TransportError as caught:
                        if type(caught) is not nca.TransportError:
                            problems.append(f"{bad}: {label} after the swap raised {type(caught).__name__}")
                    except Exception as caught:  # noqa: BLE001
                        problems.append(f"{bad}: {label} after the swap raised {type(caught).__name__}")
                    else:
                        problems.append(f"{bad}: {label} after the swap succeeded")
                if len(fake.requests) != before:
                    problems.append(f"{bad}: {len(fake.requests) - before} requests arrived over the swapped certificate")
                fake.set_cert("good")
                client.status()
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{bad}: the control failed: {type(caught).__name__}: {caught}")
            finally:
                client.close()
        return problems

    def watch_swap_problems(self, bad: str) -> list[str]:
        """A watch whose stream ends, then reconnects to a server that now presents ``bad``: ``TransportError`` and no
        second request over it."""
        problems: list[str] = []
        with process_setting("none", default_store=bad == "default_store"):
            fake = self.new_fake(cert="good")

            def swap() -> None:
                fake.set_cert(LEAF_OF.get(bad, bad))

            fake.on("GET", "/v2/events", Stream([event(1), swap], end="cut", headers={"X-NCA-Event-Cursor": "0"}),
                    Stream([event(2)], end="hold"))
            client = Cluster(fake.endpoint, api_key=fake.api_key.text, timeout=2)
            try:
                watch = client.watch()
                seen = []
                try:
                    for item in watch:
                        seen.append(item.id)
                        if len(seen) > 3:
                            break
                except nca.TransportError as caught:
                    if type(caught) is not nca.TransportError:
                        problems.append(f"{bad}: the watch raised {type(caught).__name__}")
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{bad}: the watch raised {type(caught).__name__}")
                else:
                    problems.append(f"{bad}: the watch went on over the swapped certificate")
                if seen != [1]:
                    problems.append(f"{bad}: the watch delivered {seen}")
                if len(fake.requests_to("/v2/events")) != 1:
                    problems.append(f"{bad}: {len(fake.requests_to('/v2/events'))} stream requests reached the server")
            finally:
                client.close()
        return problems

    def test_pysec_001_a_swapped_certificate_is_refused_on_the_next_call_and_the_same_client_recovers(self) -> None:
        problems: list[str] = []
        for bad in BAD_CERTS:
            problems += self.swap_problems(bad)
        self.assertEqual(problems, [])

    def test_pysec_001_a_swapped_certificate_is_refused_under_each_process_setting_too(self) -> None:
        problems: list[str] = []
        for setting in SETTINGS[1:]:
            for bad in ("other_ca", "wrong_san"):
                problems += self.swap_problems(bad, setting)
        self.assertEqual(problems, [])

    def test_pysec_001_a_watch_reconnect_to_a_swapped_certificate_is_refused(self) -> None:
        problems: list[str] = []
        for bad in BAD_CERTS:
            problems += self.watch_swap_problems(bad)
        self.assertEqual(problems, [])

    def test_pysec_001_the_name_is_checked_as_well_as_the_chain(self) -> None:
        """The right CA but a certificate that names another host: a server at 127.0.0.2 presenting the leaf made for
        127.0.0.1 is refused, and the same leaf at 127.0.0.1 is accepted."""
        wrong = self.new_fake(host="127.0.0.2")
        wrong.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        client = Cluster(wrong.endpoint, api_key=wrong.api_key.text, timeout=2)
        self.addCleanup(client.close)
        with self.assertRaises(nca.TransportError):
            client.status()
        self.assertEqual(wrong.requests, [])
        right = self.new_fake(host="127.0.0.1")
        right.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        self.assertEqual(self.cluster(right).status().id, fx.CLUSTER_STATUS["id"])

    def test_pysec_001_negative_control_a_build_with_hostname_checking_off_accepts_the_wrong_ip_certificate(self) -> None:
        with mutant_hostname_check_off():
            problems = self.refused_problems("wrong_san", "none")
        self.assertTrue(any("the call succeeded" in p for p in problems), problems)
        self.assertTrue(any("requests arrived (the secret was sent)" in p for p in problems), problems)
        self.assertEqual(self.refused_problems("wrong_san", "none"), [], "the real build refuses it")


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYEDGE-013: endpoint strings
# ═════════════════════════════════════════════════════════════════════════════════════════════

ONE_ENDPOINT = {
    "https://cluster.example.com:443": ["https://cluster.example.com", "https://cluster.example.com/", "https://CLUSTER.example.com",
                                        "https://cluster.example.com:443", "HTTPS://Cluster.Example.COM:443/"],
    "https://cluster.example.com:7400": ["cluster.example.com", "cluster.example.com:7400", "https://cluster.example.com:7400",
                                         "https://cluster.example.com:7400/", "CLUSTER.Example.COM:7400", "Cluster.Example.Com"],
    "https://192.168.1.10:7400": ["192.168.1.10", "192.168.1.10:7400", "https://192.168.1.10:7400", "https://192.168.1.10:7400/"],
    "https://[::1]:7400": ["[::1]", "[::1]:7400", "https://[::1]:7400", "https://[::1]:7400/"],
    "https://[::1]:443": ["https://[::1]", "https://[::1]:443"],
    "https://[2001:db8::1]:9000": ["[2001:DB8::1]:9000", "https://[2001:db8::1]:9000", "https://[2001:DB8::1]:9000/"],
}
HTTP_SPELLINGS = ["http://cluster.example.com", "http://cluster.example.com:7400", "HTTP://cluster.example.com", "http://192.168.1.10:7400"]


@contextlib.contextmanager
def hosts_override(mapping: dict[tuple[str, int], int], asked: list[tuple[Any, Any]]) -> Iterator[None]:
    """Name resolution through a hosts table: ``(name, port)`` resolves to 127.0.0.1 at the mapped port; any other name or
    port fails to resolve. Every lookup is recorded in ``asked``."""

    def getaddrinfo(host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0) -> list[Any]:  # noqa: A002
        asked.append((host, port))
        target = mapping.get((host, port))
        if target is None or flags & socket.AI_NUMERICHOST:
            raise socket.gaierror(socket.EAI_NONAME, "unknown host (test hosts file)")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", target))]

    with mock.patch.object(socket, "getaddrinfo", getaddrinfo):
        yield


class EndpointGapTests(FakeCase):
    KEY = make_key(pki().ca1.pem).text

    def test_pyedge_013_every_spelling_of_one_endpoint_gives_the_same_origin(self) -> None:
        """PYEDGE-013*: the 6 endpoints, each written 3 to 6 ways (scheme or none, port or default, trailing slash, upper
        case, IPv6 forms): ``cluster.endpoint`` is equal for every spelling of the same endpoint and is the ``https://``
        origin."""
        total = 0
        for origin, spellings in ONE_ENDPOINT.items():
            with self.subTest(origin):
                origins = {Cluster(spelling, api_key=self.KEY).endpoint for spelling in spellings}
                self.assertEqual(origins, {origin})
                total += len(spellings)
        self.assertGreaterEqual(total, 20)

    def test_pyedge_013_the_first_request_goes_to_exactly_the_stated_host_and_port_with_port_443_and_7400(self) -> None:
        """PYEDGE-013*: with the name resolved through a hosts table and ports mapped to the fake (so that port 443 can be
        used without privileges), the lookups and the first request name exactly the stated host and port: 443 for an
        ``https://`` URL without a port, 7400 for a bare host, the given port otherwise; nothing else is resolved."""
        for spellings, port in ((["https://localhost", "https://LOCALHOST/", "https://localhost:443", "HTTPS://localhost:443/"], 443),
                                (["localhost", "localhost:7400", "https://localhost:7400", "LOCALHOST:7400"], 7400),
                                (["localhost:8443", "https://localhost:8443/"], 8443)):
            for spelling in spellings:
                with self.subTest(spelling):
                    fake = self.new_fake()
                    fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
                    asked: list[tuple[Any, Any]] = []
                    with hosts_override({("localhost", port): fake.port}, asked):
                        client = Cluster(spelling, api_key=fake.api_key.text)
                        try:
                            self.assertEqual(client.endpoint, f"https://localhost:{port}")
                            client.status()
                        finally:
                            client.close()
                    self.assertEqual({entry for entry in asked}, {("localhost", port)})
                    first = fake.api_requests()[0]
                    self.assertEqual(first.headers["host"], f"localhost:{port}")

    def refusal_problems(self) -> list[str]:
        problems = []
        for spelling in HTTP_SPELLINGS:
            try:
                Cluster(spelling, api_key=self.KEY).close()
            except nca.ValidationError as caught:
                if type(caught) is not nca.ValidationError or caught.path != "endpoint":
                    problems.append(f"{spelling}: {caught!r}")
            else:
                problems.append(f"{spelling}: accepted")
        return problems

    def test_pyedge_013_negative_control_a_build_that_accepts_http_fails(self) -> None:
        self.assertEqual(self.refusal_problems(), [])
        with mutant_accepts_http():
            problems = self.refusal_problems()
        self.assertEqual(len(problems), len(HTTP_SPELLINGS), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYSEC-003: no redirect leaves the configured endpoint (public calls, the 300-399 sweep)
# ═════════════════════════════════════════════════════════════════════════════════════════════


class RedirectSweepTests(FakeCase):
    def sweep_problems(self, statuses: Any, *, locations: tuple[bool, ...] = (True, False)) -> list[str]:
        second = self.new_fake(host="127.0.0.2")  # another loopback address and another port
        client = self.cluster()
        problems: list[str] = []
        calls: list[tuple[str, str, Callable[[], Any]]] = [
            ("status", "/v2/cluster/status", lambda: client.status()),
            ("apps.deploy", "/v2/apps/web", lambda: client.apps.deploy(web_app())),
            ("apps.logs", "/v2/apps/web/logs", lambda: next(iter(client.apps.logs("web")))),
            ("watch", "/v2/events", lambda: next(iter(client.watch()))),
        ]
        for status in statuses:
            for with_location in locations:
                headers = {"Location": f"{second.endpoint}/v2/info?token=x"} if with_location else {}
                for label, path, run in calls:
                    method = "PUT" if label == "apps.deploy" else "GET"
                    self.fake.on(method, path, Reply(status, headers=headers))
                    self.fake.requests.clear()
                    tag = f"{label} {status} {'with' if with_location else 'without'} Location"
                    try:
                        with fast_backoff():
                            run()
                    except nca.TransportError as caught:
                        if type(caught) is not nca.TransportError or caught.status != status or str(status) not in caught.message:
                            problems.append(f"{tag}: {caught!r} status {caught.status}")
                    except Exception as caught:  # noqa: BLE001
                        problems.append(f"{tag}: raised {type(caught).__name__}")
                    else:
                        problems.append(f"{tag}: no error")
                    sent = len(self.fake.api_requests())
                    if sent != 1:
                        problems.append(f"{tag}: {sent} requests")
        if second.accepted or second.requests:
            problems.append(f"the redirect target received {second.accepted} connections and {len(second.requests)} requests")
        return problems

    def test_pysec_003_every_status_from_300_to_399_on_four_calls_is_one_request_and_a_transport_error(self) -> None:
        """PYSEC-003*: all 100 statuses 300 to 399, with and without a ``Location`` that points at a second listener on
        another loopback address and port, for ``status``, ``apps.deploy``, ``apps.logs`` and ``watch``: exact
        ``TransportError`` naming the status after exactly 1 request, and the second listener records 0 connections."""
        self.assertEqual(self.sweep_problems(range(300, 400)), [])

    def test_pysec_003_negative_control_a_redirect_following_build_reaches_the_second_listener(self) -> None:
        with mutant_follows_redirects():
            problems = self.sweep_problems((301, 302, 303, 307, 308), locations=(True,))
        self.assertTrue(any("the redirect target received" in p for p in problems), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYSEC-009: the cluster that answers must be the key's cluster (public calls)
# ═════════════════════════════════════════════════════════════════════════════════════════════

FOREIGN_ID = "aaaaaaaa-0000-4000-8000-000000000000"


class ClusterIdentityTests(FakeCase):
    def foreign(self) -> tuple[FakeCluster, Any, Any]:
        """A server of another cluster with a certificate that passes PYSEC-001, and a client whose key names this
        case's cluster."""
        other = self.new_fake(cluster_id=FOREIGN_ID)
        key = make_key(pki().ca1.pem, cluster_id=self.fake.cluster_id)
        other.accepted_keys.add(key.text)
        other.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        other.on("PUT", "/v2/apps/web", ok(fx.DEPLOYMENT))
        other.on("GET", "/v2/apps", ok(fx.page(fx.APP_DOC)))
        client = Cluster(other.endpoint, api_key=key.text)
        self.addCleanup(client.close)
        return other, client, key

    def mismatch_problems(self, other: FakeCluster, client: Any, key: Any) -> list[str]:
        problems: list[str] = []
        try:
            client.status()
        except nca.AuthenticationError as caught:
            if type(caught) is not nca.AuthenticationError or self.fake.cluster_id not in caught.message or FOREIGN_ID not in caught.message:
                problems.append(f"the first call raised {caught!r}")
            if leaks(exception_text(caught), key.leak_markers):
                problems.append("the key is in the error")
        except Exception as caught:  # noqa: BLE001
            problems.append(f"the first call raised {type(caught).__name__}")
        else:
            problems.append("the first call succeeded")
        if [r.path for r in other.requests] != ["/v2/info"]:
            problems.append(f"requests after the first call: {[r.path for r in other.requests]}")
        for label, run in (("apps.deploy", lambda: client.apps.deploy(web_app())), ("apps.list", lambda: client.apps.list())):
            try:
                run()
            except nca.AuthenticationError:
                pass
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{label} raised {type(caught).__name__}")
            else:
                problems.append(f"{label} succeeded")
        if len(other.requests) != 1:
            problems.append(f"{len(other.requests)} requests reached the server, not 1")
        return problems

    def test_pysec_009_a_matching_id_proceeds_and_a_different_one_stops_after_the_identity_check(self) -> None:
        """PYSEC-009*: through ``status``, ``apps.deploy`` and ``apps.list``: a matching id lets all three succeed; a
        different id makes the first call raise ``AuthenticationError`` naming both ids with exactly 1 request in the log,
        and ``apps.deploy`` and ``apps.list`` raise the same error with 0 further requests."""
        good = self.cluster()
        self.fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        self.fake.on("PUT", "/v2/apps/web", ok(fx.DEPLOYMENT))
        self.fake.on("GET", "/v2/apps", ok(fx.page(fx.APP_DOC)))
        self.assertEqual(good.status().id, fx.CLUSTER_STATUS["id"])
        self.assertEqual(good.apps.deploy(web_app()).id, "d-1042")
        self.assertEqual(len(good.apps.list()), 1)
        other, client, key = self.foreign()
        self.assertEqual(self.mismatch_problems(other, client, key), [])

    def test_pysec_009_negative_control_a_build_that_skips_the_comparison_lets_the_deploy_reach_the_endpoint(self) -> None:
        other, client, key = self.foreign()
        with mutant_skips_the_cluster_id_comparison(client, FOREIGN_ID):
            problems = self.mismatch_problems(other, client, key)
        self.assertTrue(any("apps.deploy succeeded" in p for p in problems), problems)
        self.assertTrue(other.api_requests(method="PUT"), "the deploy reached the foreign endpoint")


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYEDGE-001: calls after close fail without I/O
# ═════════════════════════════════════════════════════════════════════════════════════════════


class ClosedClientTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.fallback = fx.catalogue
        self.fake.on("POST", f"/v2/machines/{MACHINE_ID}:drain", ok({"state": "completed"}))
        self.fake.on("GET", "/v2/runs/r-1", ok(dict(fx.CRON_RUN, id="r-1")))
        self.fake.on("PUT", "/v2/apps/web", ok(fx.DEPLOYMENT))
        self.fake.on("GET", "/v2/secrets", ok(fx.page(*[dict(fx.SECRET, name=f"s{i}") for i in range(250)])))
        self.fake.on("GET", "/v2/events", Stream([event(1)], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        self.fake.on("GET", "/v2/apps/web/logs", Stream([fx.LOG_LINE], end="hold"))

    @staticmethod
    def forty_plus_calls(client: Any, deployment: Any) -> list[tuple[str, Callable[[], Any]]]:
        calls: list[tuple[str, Callable[[], Any]]] = [(row.id, (lambda row=row: row.call(client))) for row in ROWS]  # type: ignore[misc]
        calls += [
            ("tokens.create", lambda: client.tokens.create(scope="read")),
            ("machines.invite", lambda: client.machines.invite()),
            ("machines.drain", lambda: client.machines.drain(MACHINE_ID, timeout="2s")),
            ("deployment.status", lambda: deployment.status()),
            ("deployment.wait_ready", lambda: deployment.wait_ready(timeout="2s")),
            ("cluster.watch", lambda: client.watch()),
            ("apps.logs", lambda: client.apps.logs("web", follow=True)),
            ("crons.runs.logs", lambda: client.crons.runs.logs("r-1")),
            ("crons.runs.wait", lambda: client.crons.runs.wait("r-1", timeout="2s")),
        ]
        return calls

    def closed_problems(self, client: Any, deployment: Any) -> list[str]:
        problems: list[str] = []
        calls = self.forty_plus_calls(client, deployment)
        if len(calls) < 40:
            problems.append(f"only {len(calls)} public methods")
        before = len(self.fake.requests)
        with AuditRecorder("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", all_threads=True) as recorder:
            for label, run in calls:
                try:
                    run()
                except nca.TransportError as caught:
                    if type(caught) is not nca.TransportError or "closed" not in caught.message.lower():
                        problems.append(f"{label}: {caught!r}")
                except Exception as caught:  # noqa: BLE001
                    problems.append(f"{label}: raised {type(caught).__name__}, not TransportError")
                else:
                    problems.append(f"{label}: returned after close")
        if recorder.events:
            problems.append(f"{len(recorder.events)} socket events after close: {recorder.names[:3]}")
        if len(self.fake.requests) != before:
            problems.append(f"{len(self.fake.requests) - before} requests reached the server after close")
        return problems

    def test_pyedge_001_forty_public_methods_fail_with_no_socket_event_and_streams_end_within_two_seconds(self) -> None:
        """PYEDGE-001*: with a ``Deployment``, an ``App``, a list of 250 secrets, a running ``Watch`` and a log follow in
        hand, ``close()``: each of the 80 single-request methods and the 9 others (the multi-request issues, drain, the two
        ``Deployment`` calls, ``watch``, both log calls, ``runs.wait``) raises ``TransportError`` saying the client is
        closed, with 0 ``socket.connect`` / ``socket.getaddrinfo`` events and 0 requests; the watch and the follow end
        within 2 s and the server sees 0 open connections within 2 s; the list, the app and the deployment stay usable; a
        second ``close()`` raises nothing; ``close()`` itself sends nothing."""
        client = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
        self.addCleanup(client.close)
        deployment = client.apps.deploy(web_app())
        app = web_app()
        secrets = client.secrets.list()
        self.assertEqual(len(secrets), 250)
        watch = client.watch(cursor=0)
        follow = client.apps.logs("web", follow=True)
        ended: dict[str, Any] = {}
        started = threading.Barrier(3)

        def consume(name: str, source: Any) -> None:
            iterator = iter(source)
            next(iterator)  # the first record arrived: the stream is live
            started.wait(5)
            began = time.monotonic()
            try:
                for _ in iterator:
                    pass
                ended[name] = ("ended", time.monotonic())
            except nca.TransportError as caught:
                ended[name] = (caught, time.monotonic())
            ended[name + "_began"] = began

        threads = [threading.Thread(target=consume, args=("watch", watch), daemon=True),
                   threading.Thread(target=consume, args=("follow", follow), daemon=True)]
        for thread in threads:
            thread.start()
        started.wait(5)
        requests_before_close = len(self.fake.requests)
        closed_at = time.monotonic()
        client.close()
        self.assertEqual(len(self.fake.requests), requests_before_close, "close() sends nothing")
        for thread in threads:
            thread.join(2)
        for name in ("watch", "follow"):
            self.assertIn(name, ended, f"the {name} did not end within 2 s of close()")
            self.assertLess(ended[name][1] - closed_at, 2.0)
        self.assertTrue(self.fake.wait_open_connections(0, 2.0), f"{self.fake.open_connections} connections still open")
        client.close()  # a second close does nothing and raises nothing
        self.assertEqual(self.closed_problems(client, deployment), [])
        self.assertEqual((len(secrets), secrets[0].name, deployment.id, deployment.revision, app.id),
                         (250, "s0", "d-1042", 17, "web"))
        self.assertEqual(app.to_dict()["id"], "web")
        later = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
        self.addCleanup(later.close)
        self.assertEqual(later.status().revision, fx.CLUSTER_STATUS["revision"], "a later Cluster sees the same revision")

    def test_pyedge_001_negative_control_a_build_that_reconnects_lazily_after_close_fails(self) -> None:
        client = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
        self.addCleanup(client.close)
        deployment = client.apps.deploy(web_app())
        client.close()
        with mutant_reconnects_after_close():
            problems = self.closed_problems(client, deployment)
        self.assertTrue(any("socket events after close" in p for p in problems), problems)
        self.assertTrue(any("returned after close" in p for p in problems), problems[:5])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYEDGE-004: invalid call arguments raise ValidationError before any request
# ═════════════════════════════════════════════════════════════════════════════════════════════

BAD_DNS = ["a/b", "..", "a%b", "a b", "UPPER", "a\0b", "a\nb", "x" * 64, ""]
BAD_OPAQUE = ["", "x" * 256, "a/b", "%41", "a b", "a?b", "a#b", "a\x01b", "é", "a\nb"]
BAD_HOST = ["https://ghcr.io", "ghcr.io/img", "user@ghcr.io", "gh cr.io", "ghcr.io\n", "ftp://ghcr.io", "ghcr.io\t"]
BAD_TIMEOUTS = [0, -1, True, "5", "5x", "0s", -0.5, float("nan")]
BAD_DURATIONS = [0, -1, True, "5", "5x", "0s", "-5s", 5]  # expires_in takes Duration strings (numeric seconds are for timeouts)


def invalid_cases(client: Any) -> list[tuple[str, str, Callable[[], Any]]]:
    """``(kind, label, call)``: every call must raise ``ValidationError`` with nothing sent."""
    c = client
    cases: list[tuple[str, str, Callable[[], Any]]] = []

    def add(kind: str, label: str, call: Callable[[], Any]) -> None:
        cases.append((kind, label, call))

    dns_methods: list[tuple[str, Callable[[str], Any]]] = [
        ("apps.get", lambda v: c.apps.get(v)), ("apps.status", lambda v: c.apps.status(v)), ("apps.remove", lambda v: c.apps.remove(v)),
        ("apps.stop", lambda v: c.apps.stop(v)), ("apps.history", lambda v: c.apps.history(v)), ("apps.pods", lambda v: c.apps.pods(v)),
        ("secrets.get", lambda v: c.secrets.get(v)), ("secrets.set", lambda v: c.secrets.set(v, "x")),
        ("secrets.remove", lambda v: c.secrets.remove(v)), ("crons.get", lambda v: c.crons.get(v)),
        ("crons.runs.trigger", lambda v: c.crons.runs.trigger(v)), ("volumes.get", lambda v: c.volumes.get(v, "data")),
        ("webhooks.get", lambda v: c.webhooks.get(v)), ("Connection.source", lambda v: c.connections.deploy(nca.Connection(v, "db"))),
        ("App.id", lambda v: c.apps.deploy(nca.App(v, pod_spec=nca.PodSpec(image="i:1", memory="64Mi")))),
    ]
    for name, run in dns_methods:
        for value in BAD_DNS:
            add("dns id", f"{name}({value!r})", lambda run=run, value=value: run(value))
    opaque_methods: list[tuple[str, Callable[[str], Any]]] = [
        ("machines.get", lambda v: c.machines.get(v)), ("machines.pods", lambda v: c.machines.pods(v)),
        ("crons.runs.get", lambda v: c.crons.runs.get(v)), ("crons.runs.cancel", lambda v: c.crons.runs.cancel(v)),
        ("tokens.revoke", lambda v: c.tokens.revoke(v)), ("volumes.detached", lambda v: c.volumes.detached(v)),
        ("volumes.ready", lambda v: c.volumes.ready(v, external_id="vol-1")), ("apps.logs(pod_id)", lambda v: c.apps.logs("web", pod_id=v)),
        ("machines.drain", lambda v: c.machines.drain(v)), ("machines.remove", lambda v: c.machines.remove(v)),
    ]
    for name, run in opaque_methods:
        for value in BAD_OPAQUE:
            add("opaque id", f"{name}({value!r})", lambda run=run, value=value: run(value))
    for name, run in (("registries.get", lambda v: c.registries.get(v)), ("registries.set", lambda v: c.registries.set(v, username="u", password="p")),
                      ("registries.remove", lambda v: c.registries.remove(v)), ("registries.test", lambda v: c.registries.test(v))):
        for value in BAD_HOST:
            add("registry host", f"{name}({value!r})", lambda run=run, value=value: run(value))
    for name, call in (
        ("apps.history(limit=True)", lambda: c.apps.history("web", limit=True)), ("apps.deliveries(limit=True)", lambda: c.apps.deliveries("web", limit=True)),
        ("apps.logs(tail=True)", lambda: c.apps.logs("web", tail=True)), ("tokens.create(max_uses=True)", lambda: c.tokens.create(scope="join-as-worker", max_uses=True)),
        ("machines.invite(max_uses=True)", lambda: c.machines.invite(max_uses=True)), ("apps.remove(expected_revision=True)", lambda: c.apps.remove("web", expected_revision=True)),
        ("apps.rollback(revision=True)", lambda: c.apps.rollback("web", True)), ("cluster.deploy(expected_revision=True)", lambda: c.deploy(web_app(), expected_revision=True)),
    ):
        add("bool as int", name, call)
    for name, call in (
        ("apps.history(limit=0)", lambda: c.apps.history("web", limit=0)), ("apps.history(limit=-1)", lambda: c.apps.history("web", limit=-1)),
        ("apps.deliveries(limit=0)", lambda: c.apps.deliveries("web", limit=0)), ("webhooks.deliveries(limit=-3)", lambda: c.webhooks.deliveries("ops", limit=-3)),
        ("tokens.create(max_uses=0)", lambda: c.tokens.create(scope="join-as-worker", max_uses=0)), ("tokens.create(max_uses=-5)", lambda: c.tokens.create(scope="join-as-controller", max_uses=-5)),
        ("machines.invite(max_uses=0)", lambda: c.machines.invite(max_uses=0)), ("machines.invite(max_uses=-1)", lambda: c.machines.invite(max_uses=-1)),
    ):
        add("limit or max_uses below 1", name, call)
    for name, call in (
        ("apps.logs(tail=-1)", lambda: c.apps.logs("web", tail=-1)), ("apps.logs(tail=-2)", lambda: c.apps.logs("web", tail=-2)),
        ("apps.logs(tail=-100)", lambda: c.apps.logs("web", tail=-100)), ("runs.logs(tail=-1)", lambda: c.crons.runs.logs("r-1", tail=-1)),
        ("runs.logs(tail=-7)", lambda: c.crons.runs.logs("r-1", tail=-7)), ("apps.logs(follow, tail=-1)", lambda: c.apps.logs("web", follow=True, tail=-1)),
    ):
        add("negative tail", name, call)
    for name, call in (
        ("apps.deploy(expected_revision=-1)", lambda: c.apps.deploy(web_app(), expected_revision=-1)),
        ("cluster.deploy(expected_revision=-1)", lambda: c.deploy(web_app(), expected_revision=-1)),
        ("apps.remove(expected_revision=-5)", lambda: c.apps.remove("web", expected_revision=-5)),
        ("apps.rollback(revision=-1)", lambda: c.apps.rollback("web", -1)),
        ("apps.rollback(expected_revision=-1)", lambda: c.apps.rollback("web", 1, expected_revision=-1)),
        ("connections.remove(expected_revision=-1)", lambda: c.connections.remove("a->b/tcp", expected_revision=-1)),
        ("crons.remove(expected_revision=-1)", lambda: c.crons.remove("nightly", expected_revision=-1)),
        ("webhooks.remove(expected_revision=-1)", lambda: c.webhooks.remove("ops", expected_revision=-1)),
        ("prices.remove(expected_revision=-1)", lambda: c.prices.remove(expected_revision=-1)),
    ):
        add("revision below 0", name, call)
    for value in BAD_TIMEOUTS:
        add("timeout", f"machines.drain(timeout={value!r})", lambda value=value: c.machines.drain(MACHINE_ID, timeout=value))
        add("timeout", f"crons.runs.wait(timeout={value!r})", lambda value=value: c.crons.runs.wait("r-1", timeout=value))
    for value in BAD_DURATIONS:
        add("expires_in", f"tokens.create(expires_in={value!r})", lambda value=value: c.tokens.create(scope="read", expires_in=value))
        add("expires_in", f"machines.invite(expires_in={value!r})", lambda value=value: c.machines.invite(expires_in=value))
    for name, call in (
        ("apps.list(labels={'a': 1})", lambda: c.apps.list(labels={"a": 1})), ("machines.list(labels={'a': None})", lambda: c.machines.list(labels={"a": None})),
        ("tokens.create(labels={'a': 2})", lambda: c.tokens.create(scope="join-as-worker", labels={"a": 2})),
        ("machines.invite(labels={'a': 1})", lambda: c.machines.invite(labels={"a": 1})), ("machines.label({'a': 1})", lambda: c.machines.label(MACHINE_ID, {"a": 1})),
        ("apps.list(labels=['a'])", lambda: c.apps.list(labels=["a"])), ("usage.query(labels={1: 'a'})", lambda: c.usage.query(date(2026, 1, 1), date(2026, 1, 2), labels={1: "a"})),
        ("usage.costs(labels={'a': 1.5})", lambda: c.usage.costs(date(2026, 1, 1), date(2026, 1, 2), labels={"a": 1.5})),
    ):
        add("labels", name, call)
    for value in ("join", "Admin", "", "root", None, "join-control-plane"):
        add("enum", f"tokens.create(scope={value!r})", lambda value=value: c.tokens.create(scope=value))
    for value in ("admin", "Worker", None, ""):
        add("enum", f"machines.invite(role={value!r})", lambda value=value: c.machines.invite(role=value))
    for value in ("both", "STDOUT", None, ""):
        add("enum", f"apps.logs(stream={value!r})", lambda value=value: c.apps.logs("web", stream=value))
    for value in ("nope", "CPU", "label:", "machine_label:Bad Key", ""):
        add("enum", f"usage.query(group_by=[{value!r}])", lambda value=value: c.usage.query(date(2026, 1, 1), date(2026, 1, 2), group_by=[value]))
    add("enum", "machines.list(status='bogus')", lambda: c.machines.list(status="bogus"))
    add("enum", "crons.runs.list(state='bogus')", lambda: c.crons.runs.list(state="bogus"))
    return cases


class ArgumentSweepTests(FakeCase):
    def sweep_problems(self, only_kind: str | None = None) -> tuple[list[str], dict[str, int]]:
        client = self.cluster()
        problems: list[str] = []
        counts: dict[str, int] = {}
        for kind, label, call in invalid_cases(client):
            if only_kind and kind != only_kind:
                continue
            counts[kind] = counts.get(kind, 0) + 1
            before = len(self.fake.requests)
            try:
                call()
            except nca.ValidationError as caught:
                if type(caught) is not nca.ValidationError:
                    problems.append(f"{kind} {label}: {type(caught).__name__}")
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{kind} {label}: raised {type(caught).__name__}: {caught}")
            else:
                problems.append(f"{kind} {label}: accepted")
            if len(self.fake.requests) != before:
                problems.append(f"{kind} {label}: {len(self.fake.requests) - before} requests reached the endpoint")
        return problems, counts

    def test_pyedge_004_more_than_ninety_invalid_values_of_every_kind_raise_validation_error_and_send_nothing(self) -> None:
        """PYEDGE-004*: the record's kinds (DNS ids, opaque ids, registry hosts, bool as int, ``limit``/``max_uses`` below
        1, negative ``tail``, revision below 0, a ``timeout`` or ``expires_in`` that is zero, negative, a bool, ``"5"`` or
        ``"5x"``, labels that are not strings to strings, values outside an enum), at least 6 of each kind, through more
        than 14 methods: every call raises ``ValidationError`` (exact class) and the request log holds 0 requests."""
        problems, counts = self.sweep_problems()
        self.assertEqual(problems, [])
        self.assertGreaterEqual(sum(counts.values()), 90)
        for kind, count in counts.items():
            self.assertGreaterEqual(count, 6, kind)
        self.assertEqual(len(counts), 11, counts)
        self.assertEqual(self.fake.requests, [], "not even the handshake: nothing was sent")

    def test_pyedge_004_the_same_calls_with_valid_values_do_reach_the_endpoint(self) -> None:
        """Control: the sweep fails because of the values, not because the calls cannot be made. A 63-character id, a
        numeric-seconds ``timeout`` and a ``Duration`` ``expires_in`` are accepted and reach the endpoint."""
        client = self.cluster()
        self.fake.on("GET", f"/v2/apps/{'x' * 63}", ok(fx.APP_DOC))
        client.apps.get("x" * 63)
        self.fake.on("POST", f"/v2/machines/{MACHINE_ID}:drain", ok({"state": "completed"}))
        client.machines.drain(MACHINE_ID, timeout=5)
        client.machines.drain(MACHINE_ID, timeout="5s")
        self.fake.on("POST", "/v2/tokens", ok(fx.TOKEN_ADMIN))
        self.fake.on("POST", "/v2/tokens/4b1d0c9e7a21:confirm", ok({}))
        client.tokens.create(scope="read", expires_in="15m")
        self.assertEqual(self.fake.api_requests(path="/v2/tokens")[0].json()["expires_in"], 900000)
        self.assertEqual(len(self.fake.api_requests(path=f"/v2/machines/{MACHINE_ID}:drain")), 2)

    def test_pyedge_004_negative_control_removing_the_local_id_check_lets_requests_reach_the_endpoint(self) -> None:
        with mutant_no_local_id_check():
            problems, _ = self.sweep_problems(only_kind="dns id")
        reached = [p for p in problems if "reached the endpoint" in p]
        self.assertTrue(reached, "the id check is what keeps those calls local")
        self.assertTrue(any("apps.get('a/b')" in p for p in reached), reached[:3])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYEDGE-005: a stale expected_revision raises ConflictError
# ═════════════════════════════════════════════════════════════════════════════════════════════

STALE_ROWS = ["cluster.deploy", "apps.deploy", "apps.remove", "apps.rollback", "connections.deploy", "connections.remove",
              "crons.deploy", "crons.remove", "webhooks.deploy", "webhooks.remove", "prices.deploy", "prices.remove"]


class StaleRevisionTests(FakeCase):
    def stale_problems(self) -> list[str]:
        """Each of the 12 methods with ``expected_revision=r`` while the cluster is at r + 1: ``ConflictError`` after
        exactly one request (no re-read, no resend), nothing committed; with the matching revision the call commits."""
        problems: list[str] = []
        state = {"revision": 0, "commits": []}
        for row_id in STALE_ROWS:
            row = ROW_BY_ID[row_id]
            assert row.if_match is not None
            r = int(row.if_match)

            def handler(request: Any, row: Row = row) -> Any:
                want = request.headers.get("if-match")
                if want is not None and int(want) != state["revision"]:
                    return error(409, "conflict", f"expected revision {want}, the cluster is at {state['revision']}")
                state["commits"].append(row.id)
                state["revision"] += 1
                return Reply(row.status, row.response)

            self.fake.on(row.method, row.path, handler)
            client = self.cluster()
            self.fake.requests.clear()
            state.update(revision=r + 1, commits=[])
            try:
                row.call(client)
            except nca.ConflictError as caught:
                if type(caught) is not nca.ConflictError:
                    problems.append(f"{row_id}: {type(caught).__name__}")
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{row_id}: raised {type(caught).__name__}")
            else:
                problems.append(f"{row_id}: the stale call succeeded")
            sent = self.fake.api_requests()
            if len(sent) != 1 or sent[0].headers.get("if-match") != str(r):
                problems.append(f"{row_id}: {[(q.method, q.path, q.headers.get('if-match')) for q in sent]}")
            if state["commits"] or state["revision"] != r + 1:
                problems.append(f"{row_id}: the stale call committed ({state})")
            state.update(revision=r, commits=[])
            self.fake.requests.clear()
            try:
                row.call(client)
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{row_id}: the call with the current revision raised {type(caught).__name__}")
            if state["commits"] != [row_id] or state["revision"] != r + 1:
                problems.append(f"{row_id}: the call with the current revision left {state}")
        return problems

    def test_pyedge_005_twelve_methods_with_a_stale_revision_conflict_after_one_request_and_commit_nothing(self) -> None:
        """PYEDGE-005*: ``apps.deploy``, ``cluster.deploy``, ``apps.remove``, ``apps.rollback``, ``connections.deploy`` and
        ``remove``, ``crons.deploy`` and ``remove``, ``webhooks.deploy`` and ``remove``, ``prices.deploy`` and ``remove``:
        a stale ``expected_revision`` is exactly one request (``If-Match`` as given), ``ConflictError``, no commit; the
        current revision commits."""
        self.assertEqual(self.stale_problems(), [])

    def test_pyedge_005_negative_control_a_build_that_drops_expected_revision_lets_the_stale_call_commit(self) -> None:
        with mutant_drops_expected_revision():
            problems = self.stale_problems()
        self.assertTrue(any("the stale call succeeded" in p for p in problems), problems[:4])
        self.assertTrue(any("the stale call committed" in p for p in problems), problems[:4])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYEDGE-009: missing names raise NotFoundError
# ═════════════════════════════════════════════════════════════════════════════════════════════


class MissingAppTests(FakeCase):
    def missing_problems(self) -> list[str]:
        client = self.cluster()
        problems: list[str] = []
        calls = [("apps.status", lambda: client.apps.status("ghost")), ("apps.pods", lambda: client.apps.pods("ghost")),
                 ("apps.logs", lambda: next(iter(client.apps.logs("ghost")))), ("apps.stop", lambda: client.apps.stop("ghost")),
                 ("apps.history", lambda: client.apps.history("ghost")), ("apps.rollback", lambda: client.apps.rollback("ghost", 1))]
        routes = {"apps.status": ("GET", "/v2/apps/ghost/status"), "apps.pods": ("GET", "/v2/apps/ghost/pods"),
                  "apps.logs": ("GET", "/v2/apps/ghost/logs"), "apps.stop": ("POST", "/v2/apps/ghost:stop"),
                  "apps.history": ("GET", "/v2/apps/ghost/history"), "apps.rollback": ("POST", "/v2/apps/ghost:rollback")}
        for label, run in calls:
            method, path = routes[label]
            self.fake.on(method, path, error(404, "not_found", "app ghost does not exist", request_id="req_missing"))
            self.fake.requests.clear()
            try:
                with fast_backoff():
                    run()
            except nca.NotFoundError as caught:
                if type(caught) is not nca.NotFoundError or (caught.code, caught.status, caught.request_id, caught.message) != (
                        "not_found", 404, "req_missing", "app ghost does not exist"):
                    problems.append(f"{label}: {caught!r}")
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{label}: raised {type(caught).__name__}")
            else:
                problems.append(f"{label}: no NotFoundError")
            if len(self.fake.api_requests()) != 1:
                problems.append(f"{label}: {len(self.fake.api_requests())} requests")
        return problems

    def test_pyedge_009_the_six_app_calls_on_a_missing_app_raise_not_found_with_the_servers_message_and_request_id(self) -> None:
        """PYEDGE-009*: ``apps.status``, ``pods``, ``logs``, ``stop``, ``history`` and ``rollback`` on a missing app:
        exact ``NotFoundError`` with the server's message and request id, one request (no retry, no empty result)."""
        self.assertEqual(self.missing_problems(), [])

    def test_pyedge_009_negative_control_a_build_that_returns_none_for_a_404_fails(self) -> None:
        with mutant_not_found_gives_none():
            problems = self.missing_problems()
        self.assertGreaterEqual(len(problems), 4, problems)
        self.assertTrue(any(p.startswith("apps.stop: no NotFoundError") for p in problems), problems)

    def test_pyedge_009_every_collection_get_keeps_the_class_and_request_id_for_every_other_4xx_too(self) -> None:
        """The same ``get`` of a name that does not exist but is a name of another kind, a name deleted a moment ago: the
        daemon answers 404 for all of them and the SDK raises ``NotFoundError`` with a request id in each of the 10
        collections that have ``get``; the other 4xx keep their own class."""
        client = self.cluster()
        gets = [("apps", "/v2/apps/x", lambda: client.apps.get("x")), ("machines", f"/v2/machines/{MACHINE_ID}", lambda: client.machines.get(MACHINE_ID)),
                ("secrets", "/v2/secrets/x", lambda: client.secrets.get("x")), ("registries", "/v2/registries/ghcr.io", lambda: client.registries.get("ghcr.io")),
                ("connections", "/v2/connections/a-%3Eb%2Ftcp", lambda: client.connections.get("a->b/tcp")),
                ("volumes", "/v2/apps/x/volumes/data", lambda: client.volumes.get("x", "data")), ("crons", "/v2/crons/x", lambda: client.crons.get("x")),
                ("crons.runs", "/v2/runs/r-1", lambda: client.crons.runs.get("r-1")), ("webhooks", "/v2/webhooks/x", lambda: client.webhooks.get("x")),
                ("prices", "/v2/prices", lambda: client.prices.get())]
        self.assertEqual(len(gets), 10)
        for label, path, run in gets:
            for round_, message in enumerate(("never existed", "deleted a moment ago", "exists only as a cron")):
                with self.subTest(label, case=message):
                    self.fake.on("GET", path, error(404, "not_found", f"{label}: {message}", request_id=f"req_{round_}{label[:4]}"))
                    with self.assertRaises(nca.NotFoundError) as raised:
                        run()
                    self.assertIs(type(raised.exception), nca.NotFoundError)
                    self.assertEqual((raised.exception.message, raised.exception.request_id), (f"{label}: {message}", f"req_{round_}{label[:4]}"))
            with self.subTest(label, case="forbidden"):
                self.fake.on("GET", path, error(403, "forbidden", "no"))
                with self.assertRaises(nca.ForbiddenError):
                    run()


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYFT-012: closing the client never interrupts convergence (the part that needs no cluster)
# ═════════════════════════════════════════════════════════════════════════════════════════════


class CloseRaceTests(FakeCase):
    def close_problems(self) -> list[str]:
        """``close()`` sends nothing, and a ``close()`` that races an ``apps.deploy`` at 24 offsets leaves one commit or
        none (never two: a resend carries the same key), never a request that stops or changes the app, and the call
        returns the deployment or raises ``TransportError``."""
        problems: list[str] = []
        for offset in [i * 0.0005 for i in range(24)]:
            fake = self.new_fake()
            daemon = FakeDaemon(fake)
            client = Cluster(fake.endpoint, api_key=fake.api_key.text)
            client.status()
            sent_before = len(fake.requests)
            outcome: dict[str, Any] = {}

            def deploy() -> None:
                try:
                    outcome["result"] = client.apps.deploy(web_app())
                except BaseException as caught:  # noqa: BLE001
                    outcome["error"] = caught

            thread = threading.Thread(target=deploy)
            thread.start()
            time.sleep(offset)
            client.close()
            thread.join(5)
            if thread.is_alive():
                problems.append(f"offset {offset:.4f}: the deploy is still blocked after close()")
                continue
            time.sleep(0.05)
            error_ = outcome.get("error")
            if error_ is not None and not isinstance(error_, nca.TransportError):
                problems.append(f"offset {offset:.4f}: raised {type(error_).__name__}")
            commits = len(daemon.history.get("web", []))
            if commits > 1:
                problems.append(f"offset {offset:.4f}: {commits} commits")
            if "result" in outcome and commits != 1:
                problems.append(f"offset {offset:.4f}: the deploy returned but {commits} commits exist")
            sent = fake.requests[sent_before:]
            if any(r.method != "PUT" for r in sent) or len({r.key for r in sent}) > 1:
                problems.append(f"offset {offset:.4f}: unexpected requests {[(r.method, r.path) for r in sent]}")
            if any(r.path.endswith(":stop") for r in fake.requests):
                problems.append(f"offset {offset:.4f}: the close stopped the app")
        return problems

    def test_pyft_012_a_close_racing_a_deploy_leaves_one_commit_or_none_and_stops_nothing(self) -> None:
        self.assertEqual(self.close_problems(), [])

    def test_pyft_012_close_itself_sends_nothing(self) -> None:
        daemon = FakeDaemon(self.fake)
        client = Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
        client.apps.deploy(web_app())
        before = len(self.fake.requests)
        client.close()
        client.close()
        self.assertEqual(len(self.fake.requests), before)
        self.assertEqual(len(daemon.history["web"]), 1)

    def test_pyft_012_negative_control_a_build_whose_close_also_stops_the_app_fails(self) -> None:
        with mutant_close_also_stops_the_app():
            problems = self.close_problems()
        self.assertTrue(any("the close stopped the app" in p or "unexpected requests" in p for p in problems), problems[:4])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYCOR-030, PYCOR-031, PYCOR-040: usage and costs
# ═════════════════════════════════════════════════════════════════════════════════════════════

CTX = decimal.Context(prec=200)
START, END = date(2026, 12, 1), date(2026, 12, 9)
SHEET_SPOT_FIRST = nca.PriceSheet(rules=[nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="0.012"), nca.Price(cpu_core_hour="0.04")])
SHEET_REVERSED = nca.PriceSheet(rules=[nca.Price(cpu_core_hour="0.04")])


def cost_row(cpu: str, memory: str, disk: str, **extra: Any) -> dict[str, Any]:
    total = CTX.add(CTX.add(Decimal(cpu), Decimal(memory)), Decimal(disk))
    return {"day": None, "group": {"app_id": "api"}, "currency": "USD", "cpu": cpu, "memory": memory, "disk": disk,
            "total": format(total, "f"), "complete": True, **extra}


def usage_row(**kw: Any) -> dict[str, Any]:
    row = {"day": None, "group": {"app_id": "api"}, "pod_ms": 1000, "cpu_reserved_core_ms": 2000, "cpu_used_core_ms": 3000,
           "cpu_burst_core_ms": 4000, "memory_reserved_mib_ms": 5000, "memory_used_mib_ms": 6000, "memory_burst_mib_ms": 7000,
           "disk_mib_ms": 9000, "complete": True}
    row.update(kw)
    return row


def expected_usage(row: dict[str, Any]) -> nca.UsageRow:
    return nca.UsageRow(**{**row, "day": date.fromisoformat(row["day"]) if row["day"] else None, "group": dict(row["group"])})


COUNTERS = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
            "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
TODAY = datetime.now(timezone.utc).date()


class CostTests(FakeCase):
    VALUES = [("0.1", "0.2", "0.0"), ("0.000000000000000001", "0.000000000000000001", "0.000000000000000001"),
              ("123456789012345678.123456789", "0.000000001", "0"), ("1234567890123456789012345678901234567890", "0.1", "0.2"),
              ("0.10", "0.20", "0.00")]

    def exact_problems(self) -> list[str]:
        client = self.cluster()
        rows = [cost_row(*values) for values in self.VALUES] + [cost_row("1.5", "2.25", "0.125", currency="EUR", complete=False)]
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page(*rows)))
        problems = []
        got = client.usage.costs(START, END)
        if len(got) != len(rows):
            return [f"{len(got)} rows for {len(rows)}"]
        for index, (row, wire) in enumerate(zip(got, rows)):
            for name in ("cpu", "memory", "disk", "total"):
                value = getattr(row, name)
                if type(value) is not Decimal or value.as_tuple() != Decimal(wire[name]).as_tuple() or format(value, "f") != wire[name]:
                    problems.append(f"row {index} {name}: {value!r} for {wire[name]!r}")
            if CTX.add(CTX.add(row.cpu, row.memory), row.disk) != row.total:
                problems.append(f"row {index}: total != cpu + memory + disk")
            if (row.currency, row.complete, row.group, row.day) != (wire["currency"], wire["complete"], wire["group"], None):
                problems.append(f"row {index}: currency, complete or group changed")
        if Decimal(got[0].cpu) + Decimal(got[0].memory) != Decimal("0.3"):
            problems.append("0.1 + 0.2 is not 0.3")
        return problems

    def test_pycor_030_five_exact_values_including_a_40_digit_one_and_the_sum_identity(self) -> None:
        """PYCOR-030*: answers holding ``0.1``, ``0.2``, ``0.000000000000000001``, ``123456789012345678.123456789`` and a
        40-digit value give ``Decimal`` objects equal to the exact value (same digits), ``total == cpu + memory + disk``
        exactly (high-precision context), ``0.1 + 0.2 == 0.3``, the answer's currency and ``complete`` kept."""
        self.assertEqual(self.exact_problems(), [])

    def test_pycor_030_negative_control_a_build_that_parses_through_float_fails_the_exact_cases(self) -> None:
        with mutant_float_numbers():
            problems = self.exact_problems()
        self.assertTrue(any("0.000000000000000001" in p or "1234567890123456789012345678901234567890" in p for p in problems), problems[:4])

    COMBINATIONS: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("defaults", {}, {"start": "2026-12-01", "end": "2026-12-09", "group_by": ["app_id"], "labels": {}, "daily": False, "prices": None}),
        ("two keys in the given order", {"group_by": ("kind", "app_id")}, {"group_by": ["kind", "app_id"]}),
        ("a list of one key", {"group_by": ["cron"]}, {"group_by": ["cron"]}),
        ("a label filter", {"labels": {"team": "x", "env": "prod"}}, {"labels": {"team": "x", "env": "prod"}}),
        ("daily", {"daily": True}, {"daily": True}),
        ("a price sheet", {"prices": SHEET_SPOT_FIRST}, {"prices": SHEET_SPOT_FIRST.to_dict()}),
        ("one day, end inclusive", {"start_end": (date(2026, 12, 5), date(2026, 12, 5))}, {"start": "2026-12-05", "end": "2026-12-05"}),
        ("label keys and everything", {"group_by": ("label:team", "machine_label:zone", "instance_type"), "labels": {"a": "b"}, "daily": True,
                                       "prices": SHEET_REVERSED}, {"group_by": ["label:team", "machine_label:zone", "instance_type"],
                                                                  "labels": {"a": "b"}, "daily": True, "prices": SHEET_REVERSED.to_dict()}),
    ]

    def test_pycor_030_eight_argument_combinations_are_on_the_wire_as_given(self) -> None:
        client = self.cluster()
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page()))
        base = {"start": "2026-12-01", "end": "2026-12-09", "group_by": ["app_id"], "labels": {}, "daily": False, "prices": None}
        self.assertEqual(len(self.COMBINATIONS), 8)
        for label, kwargs, changes in self.COMBINATIONS:
            with self.subTest(label):
                kwargs = dict(kwargs)
                start, end = kwargs.pop("start_end", (START, END))
                client.usage.costs(start, end, **kwargs)
                self.assertEqual(self.fake.api_requests(path="/v2/usage:costs")[-1].json(), {**base, **changes})

    def test_pycor_030_invalid_arguments_raise_validation_error_before_any_request(self) -> None:
        client = self.cluster()
        sheet = SHEET_SPOT_FIRST
        cases = {
            "start after end": lambda: client.usage.costs(END, START),
            "start is a string": lambda: client.usage.costs("2026-12-01", END),
            "end is a datetime": lambda: client.usage.costs(START, datetime(2026, 12, 9, tzinfo=timezone.utc)),
            "start is an int": lambda: client.usage.costs(20261201, END),
            "end is None": lambda: client.usage.costs(START, None),  # type: ignore[arg-type]
            "empty group_by": lambda: client.usage.costs(START, END, group_by=()),
            "unknown group_by key": lambda: client.usage.costs(START, END, group_by=("cpu",)),
            "group_by is a string": lambda: client.usage.costs(START, END, group_by="app_id"),
            "prices is a dict": lambda: client.usage.costs(START, END, prices=sheet.to_dict()),  # type: ignore[arg-type]
            "prices is a string": lambda: client.usage.costs(START, END, prices="spot"),  # type: ignore[arg-type]
            "labels not strings": lambda: client.usage.costs(START, END, labels={"a": 1}),  # type: ignore[dict-item]
            "daily is a string": lambda: client.usage.costs(START, END, daily="yes"),  # type: ignore[arg-type]
        }
        for label, run in cases.items():
            with self.subTest(label), self.assertRaises(nca.ValidationError) as raised:
                run()
            self.assertIs(type(raised.exception), nca.ValidationError)
        self.assertEqual(self.fake.requests, [])

    def test_pycor_030_without_a_deployed_sheet_and_without_prices_the_answer_is_not_found_error(self) -> None:
        client = self.cluster()
        self.fake.on("POST", "/v2/usage:costs", error(404, "not_found", "no price sheet is deployed", request_id="req_nosheet"))
        with self.assertRaises(nca.NotFoundError) as raised:
            client.usage.costs(START, END)
        self.assertEqual((raised.exception.message, raised.exception.request_id), ("no price sheet is deployed", "req_nosheet"))
        self.assertEqual(len(self.fake.api_requests()), 1)


class CostSheetNotPersistedTests(FakeCase):
    def writes_problems(self) -> list[str]:
        """10 ``costs(prices=S1)`` calls with no sheet deployed: only ``POST /v2/usage:costs`` goes out (no ``PUT
        /v2/prices``, no deploy), the body holds S1's rules in the given order, ``prices.get()`` still answers not found
        and the revision read before and after is the same; a following ``costs()`` carries ``prices: null``."""
        problems: list[str] = []
        client = self.cluster()
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page(fx.COST_ROW)))
        self.fake.on("GET", "/v2/prices", error(404, "not_found", "no price sheet is deployed"))
        self.fake.on("PUT", "/v2/prices", ok({}))  # a build that deployed the sheet would be heard here
        self.fake.on("GET", "/v2/cluster/status", ok(fx.CLUSTER_STATUS))
        revision = client.status().revision
        for _ in range(10):
            client.usage.costs(START, END, prices=SHEET_SPOT_FIRST)
        try:
            client.prices.get()
        except nca.NotFoundError:
            pass
        else:
            problems.append("prices.get() found a sheet")
        if client.status().revision != revision:
            problems.append("the revision moved")
        shapes = sorted({(r.method, r.path) for r in self.fake.api_requests()})
        if shapes != [("GET", "/v2/cluster/status"), ("GET", "/v2/prices"), ("POST", "/v2/usage:costs")]:
            problems.append(f"requests sent: {shapes}")
        for request in self.fake.api_requests(path="/v2/usage:costs"):
            rules = request.json()["prices"]["rules"]
            if [r.get("match") for r in rules] != [{"capacity_type": "spot"}, {}]:
                problems.append(f"the rules arrived as {rules}")
        client.usage.costs(START, END)
        if self.fake.api_requests(path="/v2/usage:costs")[-1].json()["prices"] is not None:
            problems.append("a costs() without prices= carried a sheet")
        return problems

    def test_pycor_031_prices_equals_sheet_prices_one_call_and_persists_nothing(self) -> None:
        """PYCOR-031*: ten ``costs(prices=S1)`` calls against a server with no sheet leave ``prices.get()`` not found and the
        revision as it was, send nothing but the 10 pricing requests, with S1's rules in the order given; a following
        ``costs()`` without ``prices=`` carries no sheet."""
        self.assertEqual(self.writes_problems(), [])

    def test_pycor_031_negative_control_a_build_whose_prices_also_deploys_the_sheet_fails(self) -> None:
        with mutant_costs_with_prices_also_deploys():
            problems = self.writes_problems()
        self.assertTrue(any(p.startswith("requests sent:") and "PUT" in p for p in problems), problems)

    def test_pycor_031_rule_order_survives_to_dict_from_dict_and_the_wire(self) -> None:
        """The first rule whose labels all match decides, so order is part of the value: the two sheets differ, and
        ``from_dict(to_dict(sheet))`` and the request body keep the order."""
        self.assertNotEqual(SHEET_SPOT_FIRST.to_dict(), SHEET_REVERSED.to_dict())
        three = nca.PriceSheet(rules=[nca.Price(match={"zone": "a"}, cpu_core_hour="1"), nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="2"),
                                      nca.Price(cpu_core_hour="3")])
        order = [dict(rule.match) for rule in three.rules]
        self.assertEqual([dict(r.match) for r in nca.PriceSheet.from_dict(three.to_dict()).rules], order)
        client = self.cluster()
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page()))
        client.usage.costs(START, END, prices=three)
        self.assertEqual([r["match"] for r in self.fake.api_requests()[-1].json()["prices"]["rules"]], order)
        swapped = nca.PriceSheet(rules=[three.rules[1], three.rules[0], three.rules[2]])
        self.assertNotEqual(swapped.to_dict(), three.to_dict())

    def test_pycor_031_a_sheet_invalid_locally_raises_validation_error_before_any_request(self) -> None:
        client = self.cluster()
        bad = {
            "no rules": lambda: nca.PriceSheet(rules=[]),
            "the last rule has a match": lambda: nca.PriceSheet(rules=[nca.Price(match={"a": "b"}, cpu_core_hour="1")]),
            "a rule that is not a Price": lambda: nca.PriceSheet(rules=[{"cpu_core_hour": "1"}]),  # type: ignore[list-item]
            "a currency in lower case": lambda: nca.PriceSheet(currency="usd", rules=[nca.Price(cpu_core_hour="1")]),
            "a dict as prices=": lambda: client.usage.costs(START, END, prices={"rules": []}),  # type: ignore[arg-type]
        }
        for label, run in bad.items():
            with self.subTest(label), self.assertRaises(nca.ValidationError):
                run()
        self.assertEqual(self.fake.requests, [])


class UsageQueryTests(FakeCase):
    def twelve(self) -> list[tuple[str, dict[str, Any], dict[str, list[str]], list[list[dict[str, Any]]]]]:
        """``(label, kwargs, expected query, pages of answer rows)``."""
        big = 2 ** 62
        odd = 2 ** 53 + 1
        return [
            ("grouped by app_id", {}, {"group_by": ["app_id"]}, [[usage_row(), usage_row(group={"app_id": "db"}, pod_ms=7)]]),
            ("grouped by kind", {"group_by": ("kind",)}, {"group_by": ["kind"]}, [[usage_row(group={"kind": "app"}), usage_row(group={"kind": "cron"})]]),
            ("two keys", {"group_by": ["cron", "label:team"]}, {"group_by": ["cron,label:team"]},
             [[usage_row(group={"cron": "nightly", "label:team": None})]]),
            ("daily", {"daily": True}, {"group_by": ["app_id"], "daily": ["true"]},
             [[usage_row(day="2026-12-01"), usage_row(day="2026-12-02", pod_ms=5)]]),
            ("idle capacity group with None", {"group_by": ("kind", "app_id")}, {"group_by": ["kind,app_id"]},
             [[usage_row(group={"kind": "machine", "app_id": None})]]),
            ("2**62 counters", {}, {"group_by": ["app_id"]}, [[usage_row(**{name: big for name in COUNTERS})]]),
            ("2**53 + 1 counters", {}, {"group_by": ["app_id"]}, [[usage_row(**{name: odd for name in COUNTERS}), usage_row(pod_ms=odd + 2)]]),
            ("a range ending today", {"end": TODAY}, {"group_by": ["app_id"], "end": [TODAY.isoformat()]}, [[usage_row(complete=False)]]),
            ("a past range, complete or not as answered", {}, {"group_by": ["app_id"]}, [[usage_row(complete=True), usage_row(complete=False)]]),
            ("no rows", {}, {"group_by": ["app_id"]}, [[]]),
            ("two pages", {}, {"group_by": ["app_id"]}, [[usage_row(pod_ms=1)], [usage_row(pod_ms=2)]]),
            ("a label filter and machine labels", {"group_by": ("machine_label:zone", "instance_type"), "labels": {"team": "x"}},
             {"group_by": ["machine_label:zone,instance_type"], "label": ["team=x"]}, [[usage_row(group={"machine_label:zone": "a", "instance_type": "t3"})]]),
        ]

    def twelve_problems(self) -> list[str]:
        problems: list[str] = []
        cases = self.twelve()
        if len(cases) != 12:
            problems.append("not 12 answers")
        for label, kwargs, expected_query, pages in cases:
            client = self.cluster()
            script = [ok({"items": page, "next_page_token": f"p{index + 2}" if index + 1 < len(pages) else None}) for index, page in enumerate(pages)]
            self.fake.on("GET", "/v2/usage", *script)
            self.fake.requests.clear()
            start, end = START, kwargs.get("end", END)
            try:
                rows = client.usage.query(start, end, **{k: v for k, v in kwargs.items() if k != "end"})
            except Exception as caught:  # noqa: BLE001
                problems.append(f"{label}: raised {type(caught).__name__}: {caught}")
                continue
            wanted = [expected_usage(r) for page in pages for r in page]
            if rows != wanted:
                problems.append(f"{label}: rows differ: {rows[:1]} != {wanted[:1]}")
            for row, wire in zip(rows, [r for page in pages for r in page]):
                for name in COUNTERS:
                    if type(getattr(row, name)) is not int or getattr(row, name) != wire[name]:
                        problems.append(f"{label}: {name} is {getattr(row, name)!r}, the answer says {wire[name]!r}")
                if (row.day is None) != (wire["day"] is None) or (row.day is not None and type(row.day) is not date):
                    problems.append(f"{label}: day is {row.day!r}")
            query = self.fake.api_requests(path="/v2/usage")[0].query
            want = {"start": [start.isoformat()], "end": [end.isoformat()], **expected_query}
            if query != want:
                problems.append(f"{label}: query {query} != {want}")
        return problems

    def test_pycor_040_twelve_answers_give_rows_equal_to_the_answers_with_the_stated_types(self) -> None:
        """PYCOR-040*: grouped, daily, with ``None`` groups, 2**62 and 2**53 + 1 counters, a range ending today (and
        ``complete`` taken from the answer in both directions, never worked out locally), no rows, two pages, label and
        machine-label groups: rows equal the answers (``int`` counters, ``date`` days only when the answer has one), and the
        request carries each argument as given."""
        self.assertEqual(self.twelve_problems(), [])

    def test_pycor_040_negative_control_a_build_that_parses_counters_through_float_fails_the_2_53_plus_1_case(self) -> None:
        with mutant_float_numbers():
            problems = self.twelve_problems()
        self.assertTrue(any(p.startswith("2**53 + 1 counters") for p in problems), problems[:3])

    def test_pycor_040_eight_invalid_arguments_raise_validation_error_before_any_request(self) -> None:
        client = self.cluster()
        cases = {
            "start after end": lambda: client.usage.query(END, START),
            "start is a string": lambda: client.usage.query("2026-12-01", END),  # type: ignore[arg-type]
            "end is a datetime": lambda: client.usage.query(START, datetime(2026, 12, 9)),
            "end is None": lambda: client.usage.query(START, None),  # type: ignore[arg-type]
            "empty group_by": lambda: client.usage.query(START, END, group_by=()),
            "unknown group_by key": lambda: client.usage.query(START, END, group_by=("cpu",)),
            "a key with a space": lambda: client.usage.query(START, END, group_by=("label:a b",)),
            "group_by is a string": lambda: client.usage.query(START, END, group_by="app_id"),  # type: ignore[arg-type]
            "daily is not a bool": lambda: client.usage.query(START, END, daily=1),  # type: ignore[arg-type]
            "labels not strings": lambda: client.usage.query(START, END, labels={"a": 1}),  # type: ignore[dict-item]
        }
        for label, run in cases.items():
            with self.subTest(label), self.assertRaises(nca.ValidationError) as raised:
                run()
            self.assertIs(type(raised.exception), nca.ValidationError)
        self.assertEqual(self.fake.requests, [])

    def test_pycor_040_a_repeated_group_by_key_raises_validation_error_before_any_request(self) -> None:
        client = self.cluster()
        for run in (lambda: client.usage.query(START, END, group_by=("app_id", "app_id")),
                    lambda: client.usage.query(START, END, group_by=["kind", "app_id", "kind"]),
                    lambda: client.usage.query(START, END, group_by=("label:team", "label:team"))):
            with self.assertRaises(nca.ValidationError):
                run()
        self.assertEqual(self.fake.requests, [])

    def test_pycor_040_costs_refuses_a_repeated_group_by_key_like_query(self) -> None:
        client = self.cluster()
        with self.assertRaises(nca.ValidationError):
            client.usage.costs(START, END, group_by=("app_id", "app_id"))
        self.assertEqual(self.fake.requests, [])


class UsageGroupByTests(FakeCase):
    """PYCOR-040 (decision 59, 63): a repeated ``group_by`` key is a ``ValidationError`` before any request, for ``usage.query`` and
    ``usage.costs`` alike, whatever the container the keys come in.

    Case: v2.md 11.12 lists the keys in lower case (``kind app_id cron volume machine_id instance_type label:<key>
    machine_label:<key>``) and says an unknown key is ``invalid``; a label key is lower case (v2.md 1). Keys are therefore case
    sensitive: ``"APP_ID"`` and ``"label:Team"`` are unknown keys, not repeats of ``"app_id"`` and ``"label:team"``, and are
    refused as unknown at their own index.
    """

    PLAIN = ("kind", "app_id", "cron", "volume", "machine_id", "instance_type")
    EVERY = PLAIN + ("label:team", "machine_label:zone")

    # (label, keys, index of the key that is refused)
    REPEATED = [
        ("adjacent", ("app_id", "app_id"), 1),
        ("apart", ("kind", "app_id", "kind"), 2),
        ("three times", ("cron", "cron", "cron"), 1),
        ("three times, apart", ("volume", "kind", "volume", "app_id", "volume"), 2),
        ("a label key repeated", ("label:team", "label:team"), 1),
        ("a label key repeated, apart", ("label:team", "app_id", "label:team"), 2),
        ("a machine label key repeated", ("machine_label:zone", "instance_type", "machine_label:zone"), 2),
        ("the last key repeats the first", ("machine_id", "instance_type", "cron", "machine_id"), 3),
        ("two keys each repeated: the first repeat in order", ("kind", "app_id", "app_id", "kind"), 2),
    ]

    def containers(self, keys: tuple[str, ...]) -> list[tuple[str, Any]]:
        return [("tuple", tuple(keys)), ("list", list(keys))]

    def calls(self, client: Any) -> list[tuple[str, Callable[[Any], Any]]]:
        return [("usage.query", lambda keys: client.usage.query(START, END, group_by=keys)),
                ("usage.costs", lambda keys: client.usage.costs(START, END, group_by=keys))]

    def test_pycor_040_every_repeated_key_form_is_refused_naming_the_key_and_its_index_with_no_request(self) -> None:
        client = self.cluster()
        problems: list[str] = []
        for label, keys, index in self.REPEATED:
            for call, run in self.calls(client):
                for kind, container in self.containers(keys):
                    try:
                        run(container)
                    except nca.ValidationError as error:
                        wanted = f"group_by[{index}]"
                        if error.path != wanted or not error.message.startswith(f"{wanted}: ") or repr(keys[index]) not in error.message:
                            problems.append(f"{call} {label} as a {kind}: path {error.path!r}, message {error.message!r}, wanted {wanted} naming {keys[index]!r}")
                        if type(error) is not nca.ValidationError:
                            problems.append(f"{call} {label} as a {kind}: {type(error).__name__}")
                    except Exception as error:  # noqa: BLE001
                        problems.append(f"{call} {label} as a {kind}: raised {type(error).__name__}: {error}")
                    else:
                        problems.append(f"{call} {label} as a {kind}: accepted")
        self.assertEqual(problems, [])
        self.assertEqual(self.fake.requests, [], "nothing was sent for any of them")

    def test_pycor_040_a_generator_is_not_a_sequence_and_is_refused_before_any_request_repeated_key_or_not(self) -> None:
        """``group_by`` is a ``Sequence`` (``query(..., group_by: Sequence[str] = ("app_id",))``): a generator, one-shot and unsized,
        is refused as a whole at ``group_by``, whether it repeats a key or not, and nothing is sent."""
        client = self.cluster()
        for call, run in self.calls(client):
            for label, keys in [("a repeated key", ("app_id", "app_id")), ("valid keys", ("kind", "app_id"))]:
                with self.subTest(call=call, keys=label):
                    with self.assertRaises(nca.ValidationError) as caught:
                        run(key for key in keys)
                    self.assertEqual(caught.exception.path, "group_by")
        self.assertEqual(self.fake.requests, [])

    def test_pycor_040_other_letter_case_is_another_key_and_unknown_never_a_repeat(self) -> None:
        client = self.cluster()
        cases = [(("app_id", "APP_ID"), 1), (("App_Id", "app_id"), 0), (("label:team", "label:Team"), 1), (("label:Team", "label:team"), 0),
                 (("machine_label:zone", "Machine_Label:zone"), 1), (("kind", "Kind"), 1), (("LABEL:team", "label:team"), 0)]
        for call, run in self.calls(client):
            for keys, index in cases:
                with self.subTest(call=call, keys=keys), self.assertRaises(nca.ValidationError) as caught:
                    run(keys)
                self.assertEqual(caught.exception.path, f"group_by[{index}]")
                self.assertTrue(caught.exception.message.startswith(f"group_by[{index}]: must be one of"), caught.exception.message)
                self.assertNotIn("repeated", caught.exception.message, "a different spelling is an unknown key, not a repeat")
        self.assertEqual(self.fake.requests, [])

    def test_pycor_040_an_unknown_key_after_a_repeat_or_before_it_is_reported_by_index_order(self) -> None:
        """The first refused key in the order given: a repeat at index 1 before an unknown key at 2, and the reverse."""
        client = self.cluster()
        for call, run in self.calls(client):
            for keys, index in [(("app_id", "app_id", "cpu"), 1), (("app_id", "cpu", "app_id"), 1), (("cpu", "app_id", "app_id"), 0)]:
                with self.subTest(call=call, keys=keys), self.assertRaises(nca.ValidationError) as caught:
                    run(keys)
                self.assertEqual(caught.exception.path, f"group_by[{index}]")
        self.assertEqual(self.fake.requests, [])

    def test_pycor_040_valid_combinations_of_every_documented_key_go_out_in_the_callers_order_in_both_calls(self) -> None:
        client = self.cluster()
        self.fake.on("GET", "/v2/usage", ok(fx.page()))
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page()))
        every = self.EVERY
        combos = [(key,) for key in every]
        combos += [every, tuple(reversed(every)), ("label:team", "machine_label:team"), ("machine_label:team", "label:team"),
                   ("label:a", "label:b", "label:c"), ("instance_type", "kind", "label:team", "app_id"), ("machine_label:zone", "machine_label:rack"),
                   ("volume", "cron"), ("cron", "volume")]
        for keys in combos:
            for kind, container in self.containers(keys):
                with self.subTest(keys=keys, container=kind):
                    client.usage.query(START, END, group_by=container)
                    self.assertEqual(self.fake.api_requests(path="/v2/usage")[-1].query["group_by"], [",".join(keys)])
                    client.usage.costs(START, END, group_by=container)
                    self.assertEqual(self.fake.api_requests(path="/v2/usage:costs")[-1].json()["group_by"], list(keys))
        self.assertEqual(len(self.fake.api_requests(path="/v2/usage")), 2 * len(combos))
        self.assertEqual(len(self.fake.api_requests(path="/v2/usage:costs")), 2 * len(combos))

    def test_pycor_040_negative_control_a_build_that_lets_a_repeated_key_through_sends_the_request(self) -> None:
        """A mutation of the grouping check that no longer looks for repeats: the same call is now answered by the endpoint, so the
        zero-request checks above fail on it."""
        client = self.cluster()
        self.fake.on("GET", "/v2/usage", ok(fx.page()))
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page()))
        with mock.patch.object(_usage, "_group_by", lambda value: list(value)):
            client.usage.query(START, END, group_by=("app_id", "app_id"))
            client.usage.costs(START, END, group_by=("app_id", "app_id"))
        self.assertEqual(len(self.fake.api_requests(path="/v2/usage")), 1)
        self.assertEqual(len(self.fake.api_requests(path="/v2/usage:costs")), 1)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYCOR-039: autoscaling declared through the SDK (the part that needs no cluster)
# ═════════════════════════════════════════════════════════════════════════════════════════════

AUTOSCALE = nca.Autoscale(min=1, max=4, rules=[nca.Metric.custom("queue_depth", target=100, source="external", max_age="20s")],
                          scale_up_cooldown="5s", scale_down_cooldown="10s")


class AutoscaleWireTests(FakeCase):
    def declaration_problems(self) -> list[str]:
        client = self.cluster()
        self.fake.on("PUT", "/v2/apps/web", ok(fx.DEPLOYMENT))
        client.apps.deploy(web_app(scale=AUTOSCALE))
        scale = self.fake.api_requests(path="/v2/apps/web")[-1].json()["scale"]
        problems = []
        if (scale.get("min"), scale.get("max")) != (1, 4):
            problems.append(f"bounds sent as {scale.get('min')}..{scale.get('max')}")
        rule = (scale.get("rules") or [{}])[0]
        want = {"name": "queue_depth", "target": 100, "source": "external", "max_age": 20000}
        if {k: rule.get(k) for k in want} != want:
            problems.append(f"the custom rule arrived as {rule}")
        if 5000 not in scale.values() or 10000 not in scale.values():
            problems.append(f"the cooldowns arrived as {scale}")
        return problems

    def test_pycor_039_the_declaration_is_sent_as_declared_with_max_age_and_cooldowns_in_milliseconds(self) -> None:
        self.assertEqual(self.declaration_problems(), [])

    def test_pycor_039_negative_control_a_build_that_drops_max_age_from_the_declaration_fails(self) -> None:
        with mutant_drops_max_age():
            problems = self.declaration_problems()
        self.assertTrue(any("the custom rule arrived as" in p for p in problems), problems)

    def test_pycor_039_without_rules_the_declaration_carries_the_cpu_70_policy_explicitly(self) -> None:
        client = self.cluster()
        self.fake.on("PUT", "/v2/apps/web", ok(fx.DEPLOYMENT))
        client.apps.deploy(web_app(scale=nca.Autoscale(min=1, max=3)))
        rules = self.fake.api_requests(path="/v2/apps/web")[-1].json()["scale"]["rules"]
        self.assertEqual([(r["type"], r["target"]) for r in rules], [("cpu", 70)])

    def test_pycor_039_a_push_carries_name_value_pod_id_and_integer_milliseconds_for_any_aware_zone(self) -> None:
        """PYCOR-039*: the push body: name, value, ``pod_id`` and the timestamp as integer Unix milliseconds, equal for the
        same instant written in UTC and in a +05:30 offset; defaults are ``null``."""
        client = self.cluster()
        self.fake.on("POST", "/v2/apps/web/metrics", ok({}))
        utc = datetime(2026, 12, 9, 10, 14, 3, 250000, tzinfo=timezone.utc)
        india = utc.astimezone(timezone(timedelta(hours=5, minutes=30)))
        for stamp in (utc, india):
            client.apps.metrics_push("web", "queue_depth", 250, pod_id="web:0:1", timestamp=stamp)
        client.apps.metrics_push("web", "queue_depth", 0)
        bodies = [r.json() for r in self.fake.api_requests(path="/v2/apps/web/metrics")]
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual({k: bodies[0][k] for k in ("name", "value", "pod_id")}, {"name": "queue_depth", "value": 250, "pod_id": "web:0:1"})
        self.assertIs(type(bodies[0]["timestamp"]), int)
        self.assertEqual(bodies[0]["timestamp"], 1796811243250)
        self.assertEqual((bodies[2]["value"], bodies[2]["pod_id"], bodies[2]["timestamp"]), (0, None, None))

    def test_pycor_039_a_naive_datetime_and_other_bad_samples_raise_validation_error_with_no_request(self) -> None:
        client = self.cluster()
        for label, run in {
            "naive datetime": lambda: client.apps.metrics_push("web", "queue_depth", 1, timestamp=datetime(2026, 12, 9, 10, 0)),
            "a date": lambda: client.apps.metrics_push("web", "queue_depth", 1, timestamp=date(2026, 12, 9)),  # type: ignore[arg-type]
            "an int timestamp": lambda: client.apps.metrics_push("web", "queue_depth", 1, timestamp=1796811243000),  # type: ignore[arg-type]
            "nan": lambda: client.apps.metrics_push("web", "queue_depth", float("nan")),
            "inf": lambda: client.apps.metrics_push("web", "queue_depth", float("inf")),
            "a string value": lambda: client.apps.metrics_push("web", "queue_depth", "5"),  # type: ignore[arg-type]
            "a bool value": lambda: client.apps.metrics_push("web", "queue_depth", True),
            "a bad name": lambda: client.apps.metrics_push("web", "Queue Depth", 1),
        }.items():
            with self.subTest(label), self.assertRaises(nca.ValidationError):
                run()
        self.assertEqual(self.fake.requests, [])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYSEC-004: API keys and token values never leak into text
# ═════════════════════════════════════════════════════════════════════════════════════════════

SKIP_WALK = (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, type, types.CodeType, types.FrameType)


def walk_for(markers: list[str], roots: list[Any]) -> list[str]:
    """The markers found in any ``str``, ``bytes`` or ``bytearray`` reachable from ``roots`` through ``gc.get_referents``."""
    found: list[str] = []
    seen: set[int] = set()
    stack = list(roots)
    visited = 0
    while stack:
        obj = stack.pop()
        if id(obj) in seen or isinstance(obj, SKIP_WALK):
            continue
        seen.add(id(obj))
        visited += 1
        if isinstance(obj, (str, bytes, bytearray)):
            text = obj if isinstance(obj, str) else bytes(obj).decode("latin-1")
            found += [m[:10] + "..." for m in markers if m and (m in text)]
            continue
        stack.extend(gc.get_referents(obj))
    assert visited > 20, "the scan must actually walk the objects"
    return found


class RecordingLogs(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class KeyTextSweepTests(FakeCase):
    def echo(self) -> str:
        key = self.fake.api_key
        return f"echoed request headers - Authorization: Bearer {key.text}; secret {key.secret_part}; meta {key.meta_part}"

    def provoke(self, client: Any) -> dict[str, BaseException]:
        """One exception of each of the 14 classes (a server that echoes the request headers in every message)."""
        echo = self.echo()
        fake = self.fake
        fake.check_auth = False
        raised: dict[str, BaseException] = {}

        def run(name: str, call: Callable[[], Any]) -> None:
            try:
                with fast_backoff():
                    call()
            except BaseException as caught:  # noqa: BLE001
                raised[name] = caught
            else:
                raised[name] = AssertionError(f"{name}: no error")

        for name, status, code, path in (("ContainerAppsError", 500, "internal", "a"), ("ValidationError", 400, "invalid", "b"),
                                         ("AuthenticationError", 401, "unauthenticated", "c"), ("ForbiddenError", 403, "forbidden", "d"),
                                         ("NotFoundError", 404, "not_found", "e"), ("ConflictError", 409, "conflict", "f"),
                                         ("UnavailableError", 503, "unavailable", "g")):
            fake.on("GET", f"/v2/apps/{path}", error(status, code, echo, path=echo))
            run(name, lambda path=path: client.apps.get(path))
        fake.on("GET", "/v2/apps/h", Drop())
        run("TransportError", lambda: client.apps.get("h"))
        fake.on("POST", "/v2/apps/i:restart", unknown_outcome(echo))
        run("UnknownOutcomeError", lambda: client.apps.restart("i"))
        fake.on("GET", "/v2/runs/r-1", ok(dict(fx.CRON_RUN, id="r-1", state="running", message=echo)))
        run("TimeoutError", lambda: client.crons.runs.wait("r-1", timeout=0.4))
        fake.on("PUT", "/v2/apps/web", ok(fx.DEPLOYMENT))
        deployment = client.apps.deploy(web_app())
        for name, state in (("DeploymentFailedError", "failed"), ("SupersededError", "superseded"), ("DeploymentStoppedError", "stopped")):
            status = dict(fx.DEPLOYMENT_STATUS, state=state, message=echo, apps=[dict(fx.APP_STATUS, message=echo)])
            fake.on("GET", "/v2/deployments/d-1042", ok(status))
            run(name, lambda: deployment.wait_ready(timeout="5s"))
        fake.on("GET", "/v2/events", Stream([{"error": {"code": "cursor_expired", "message": echo}}], end="close", headers={"X-NCA-Event-Cursor": "5"}))
        run("CursorExpiredError", lambda: next(iter(client.watch(cursor=5))))
        return raised

    CLASSES = {name: getattr(nca, name) for name in (
        "ContainerAppsError", "ValidationError", "AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError", "UnavailableError",
        "TransportError", "UnknownOutcomeError", "TimeoutError", "DeploymentFailedError", "SupersededError", "DeploymentStoppedError",
        "CursorExpiredError")}

    def leak_problems(self) -> list[str]:
        problems: list[str] = []
        key = self.fake.api_key
        logs = RecordingLogs()
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(logs)
        root.setLevel(logging.DEBUG)
        try:
            with warnings.catch_warnings(record=True) as caught_warnings:
                warnings.simplefilter("always")
                client = self.cluster()
                raised = self.provoke(client)
                token_fake = self.fake
                token_fake.on("POST", "/v2/machines:invite", Reply(201, fx.TOKEN_JOIN))
                token_fake.on("POST", "/v2/tokens/4b1d0c9e7a22:confirm", error(500, "internal", f"confirm failed for {fx.TOKEN_JOIN['value']} {fx.TOKEN_JOIN['bootstrap']}"))
                try:
                    with fast_backoff():
                        client.machines.invite()
                except nca.ContainerAppsError as caught:
                    raised["invite confirm"] = caught
                token_fake.on("POST", "/v2/tokens/4b1d0c9e7a22:confirm", ok({}))
                token = client.machines.invite()
                if fx.TOKEN_JOIN["value"] in repr(token) + str(token) or fx.TOKEN_JOIN["bootstrap"] in repr(token) + str(token):
                    problems.append("repr(token) shows the value or the bootstrap")
        finally:
            root.removeHandler(logs)
            root.setLevel(old_level)
        for name, cls in self.CLASSES.items():
            caught = raised.get(name)
            if caught is None or type(caught) is not cls:
                problems.append(f"{name}: provoked {type(caught).__name__ if caught is not None else None}: {caught}")
        if len(raised) < 14:
            problems.append(f"only {len(raised)} exceptions provoked")
        markers = list(key.leak_markers)
        token_markers = [fx.TOKEN_JOIN["value"], fx.TOKEN_JOIN["bootstrap"]]
        for name, caught in raised.items():
            text = exception_text(caught)
            hits = leaks(text, markers + token_markers)
            if hits:
                problems.append(f"{name}: leaks {[h[:12] for h in hits]}")
        texts = "\n".join(r.getMessage() for r in logs.records) + "\n".join(str(w.message) for w in caught_warnings)
        if leaks(texts, markers + token_markers):
            problems.append("a log record or a warning holds a key or a token value")
        sdk_logs = [r for r in logs.records if r.name.startswith("nabedra")]
        if sdk_logs:
            problems.append(f"the SDK emitted {len(sdk_logs)} log records")
        if caught_warnings and any("nabedra" in str(w.filename) for w in caught_warnings):
            problems.append("the SDK emitted warnings")
        gc.collect()
        hits = walk_for(markers + token_markers, [client])
        if hits:
            problems.append(f"objects reachable from the Cluster hold {hits}")
        return problems

    def test_pysec_004_one_exception_of_each_of_the_14_classes_with_a_header_echoing_server_leaks_nothing(self) -> None:
        """PYSEC-004*: the root logger at DEBUG capturing every record and ``warnings`` recording all: one exception of each
        of the 14 classes from a server that echoes the request headers (``Authorization``, the key's secret and metadata
        parts) in every message and path, and a token confirm that echoes the issued value and its bootstrap script: 0 hits
        for the key, its secret part, its metadata part, the token value and the bootstrap in the formatted traceback
        (chained), ``repr``, ``str``, log records and warnings, and in every ``str`` and ``bytes`` object reachable from the
        ``Cluster`` through ``gc.get_referents``; ``repr(token)`` shows neither value nor bootstrap."""
        self.assertEqual(self.leak_problems(), [])

    def test_pysec_004_negative_control_a_build_that_puts_request_headers_in_transport_error_messages_fails(self) -> None:
        with mutant_headers_in_transport_errors():
            problems = self.leak_problems()
        self.assertTrue(any(p.startswith("TransportError: leaks") for p in problems), problems[:4])


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYSEC-006: secret and registry values are never retained
# ═════════════════════════════════════════════════════════════════════════════════════════════


class RetainedValueTests(FakeCase):
    def retained_problems(self) -> list[str]:
        problems: list[str] = []
        daemon = FakeDaemon(self.fake)
        self.fake.on("PUT", "/v2/registries/ghcr.io", ok(fx.REGISTRY))
        self.fake.on("PUT", "/v2/registries/quay.io", ok(dict(fx.REGISTRY, host="quay.io")))
        client = self.cluster()
        secrets_values = [os.urandom(20).hex() for _ in range(6)]
        passwords = [os.urandom(20).hex() for _ in range(2)]
        results: list[Any] = []
        for index, name in enumerate(("s-one", "s-two", "s-three")):
            results.append(client.secrets.set(name, secrets_values[index]))
            results.append(client.secrets.rotate(name, secrets_values[index + 3]))
        results.append(client.registries.set("ghcr.io", username="bot", password=passwords[0]))
        results.append(client.registries.set("quay.io", username="bot", password=passwords[1]))
        failing = os.urandom(20).hex()
        self.fake.on("PUT", "/v2/secrets/bad-one", error(400, "invalid", f"the value {failing} is not acceptable", path="value"))
        raised: list[BaseException] = []
        try:
            client.secrets.set("bad-one", failing)
        except nca.ValidationError as caught:
            raised.append(caught)
        else:
            problems.append("the scripted invalid answer did not raise")
        self.fake.on("POST", "/v2/secrets/s-one:rotate", Drop())
        try:
            with fast_backoff():
                client.secrets.rotate("s-one", failing)
        except nca.UnknownOutcomeError as caught:
            raised.append(caught)
        markers = secrets_values + passwords + [failing]
        self.fake.on("GET", "/v2/secrets", ok(fx.page(fx.SECRET)))
        self.fake.on("GET", "/v2/registries", ok(fx.page(fx.REGISTRY)))
        results += client.secrets.list() + client.registries.list()
        texts = [exception_text(e) for e in raised] + [repr(r) + str(r) for r in results]
        for text in texts:
            hits = leaks(text, markers)
            if hits:
                problems.append(f"a text holds a value: {text[:60]!r}")
        gc.collect()
        hits = walk_for(markers, [client] + results)
        if hits:
            problems.append(f"objects reachable from the Cluster or its results hold {hits}")
        for info in results[:6]:
            if any(hasattr(info, attribute) for attribute in ("value", "password")):
                problems.append(f"{type(info).__name__} has a value field")
        return problems

    def test_pysec_006_secret_holds_only_a_name_and_references_serialise_only_the_name(self) -> None:
        self.assertEqual(list(inspect.signature(nca.Secret).parameters), ["name"])
        secret = nca.Secret("db-password")
        holder = {name: getattr(secret, name) for name in dir(secret) if not name.startswith("__") and not callable(getattr(secret, name))}
        self.assertEqual(holder, {"name": "db-password"})
        spec = nca.PodSpec(image="i:1", memory="64Mi", env={"DB": secret, "PLAIN": "x"})
        self.assertEqual(spec.to_dict()["env"]["DB"], {"secret": "db-password"})
        hook = nca.Webhook("ops-slack", url="https://hooks.example.com/nca", events=["app.*"], secret=secret)
        self.assertEqual(hook.to_dict()["secret"], {"secret": "db-password"})
        self.assertEqual(sorted(vars(type(secret).__mro__[0]).get("__slots__", ()) or ["name"]), ["name"])
        for text in (repr(secret), repr(spec), repr(hook), json.dumps(hook.to_dict()), json.dumps(spec.to_dict())):
            self.assertNotIn("hunter2", text)

    def test_pysec_006_after_set_rotate_registry_logins_and_a_failure_no_object_holds_a_value(self) -> None:
        """PYSEC-006*: 3 ``set`` and 3 ``rotate`` calls and 2 ``registries.set`` logins with unique 40-character values, one
        ``set`` failing with a scripted ``invalid`` answer that quotes its value and one ``rotate`` whose answer is lost:
        after ``gc.collect()``, 0 occurrences of any value in a ``str`` or ``bytes`` object reachable from the ``Cluster``
        or from what the calls returned, and none in an exception text or ``repr``; ``SecretInfo`` and ``RegistryInfo``
        have no value field."""
        self.assertEqual(self.retained_problems(), [])

    def test_pysec_006_negative_control_a_build_that_keeps_the_last_request_body_on_its_transport_fails(self) -> None:
        with mutant_keeps_last_request_body():
            problems = self.retained_problems()
        self.assertTrue(any("objects reachable from the Cluster" in p for p in problems), problems)


# ═════════════════════════════════════════════════════════════════════════════════════════════
# PYSEC-010 (what the SDK itself decides) and PYSEC-011 (the exact one-second margins)
# ═════════════════════════════════════════════════════════════════════════════════════════════


class JoinTokenAsKeyTests(FakeCase):
    def test_pysec_010_a_join_token_value_cannot_be_used_as_api_key_at_all(self) -> None:
        """PYSEC-010 / decision 41: a join token's value is ``ncaj_...`` (v2.md section 11.6), not an ``nca_v1`` key, so
        ``Cluster(endpoint, api_key=<join token>)`` is refused locally with ``ValidationError`` (no request, no echo of the
        value) for both join scopes: it can never administer the cluster."""
        for scope_value in (fx.TOKEN_JOIN["value"], "ncaj_" + "A" * 120):
            with self.subTest(scope_value[:12]), self.assertRaises(nca.ValidationError) as raised:
                Cluster(self.fake.endpoint, api_key=scope_value)
            self.assertEqual(leaks(exception_text(raised.exception), [scope_value]), [])
        self.assertEqual(self.fake.requests, [])


class SignatureMarginTests(unittest.TestCase):
    SECRET = "whsec-0123456789abcdefghijklmnopqrstuv"
    BODY = b'{"id":7,"cursor":7,"type":"app.ready","timestamp":1765275243000,"cluster_id":"c","data":{}}'

    def headers(self, t: int) -> dict[str, str]:
        import hashlib
        import hmac

        digest = hmac.new(self.SECRET.encode(), f"{t}.".encode() + self.BODY, hashlib.sha256).hexdigest()
        return {"X-NCA-Signature": f"t={t},v1={digest}"}

    def test_pysec_011_one_second_inside_max_skew_is_accepted_and_one_second_outside_is_rejected_both_ways(self) -> None:
        """PYSEC-011*: at ``max_skew`` minus 1 s a delivery is accepted and at ``max_skew`` plus 1 s it is rejected with
        ``AuthenticationError``, older and newer, for the default 5 minutes and for 30 s and 1 h."""
        from nabedra_container_apps import webhook

        for max_skew, seconds in ((None, 300), ("30s", 30), ("1h", 3600)):
            kwargs = {} if max_skew is None else {"max_skew": max_skew}
            for direction in (-1, 1):
                now = time.time_ns() // 1_000_000
                with self.subTest(max_skew=max_skew, direction=direction):
                    inside = now + direction * (seconds - 1) * 1000
                    outside = now + direction * (seconds + 1) * 1000
                    self.assertEqual(webhook.verify(self.BODY, self.headers(inside), secret=self.SECRET, **kwargs).id, 7)
                    with self.assertRaises(nca.AuthenticationError) as raised:
                        webhook.verify(self.BODY, self.headers(outside), secret=self.SECRET, **kwargs)
                    self.assertIs(type(raised.exception), nca.AuthenticationError)


# __END__
