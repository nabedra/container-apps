"""Shared test helpers: a base case with a fake cluster, audit-hook recording and leak scans."""

from __future__ import annotations

import sys
import threading
import traceback
import unittest
from typing import Any, Iterable

from .fake_cluster import FakeCluster

__all__ = ["AuditRecorder", "FakeCase", "call", "exception_text", "fast_backoff", "leaks", "run_parallel"]


# ── audit hook recording ────────────────────────────────────────────────────────────────────

_ACTIVE: list[AuditRecorder] = []
_INSTALLED = False
_INSTALL_LOCK = threading.Lock()


def _hook(event: str, args: tuple[Any, ...]) -> None:
    for recorder in _ACTIVE:
        recorder._see(event, args)


class AuditRecorder:
    """Records the audit events whose name starts with one of ``prefixes`` while it is active.

    By default only events raised by the thread that entered the ``with`` block count, so the fake
    cluster's own threads do not show up. ``AuditRecorder("socket.", "open")`` records sockets and
    file opens.
    """

    def __init__(self, *prefixes: str, all_threads: bool = False) -> None:
        self.prefixes = prefixes
        self.all_threads = all_threads
        self.events: list[tuple[str, tuple[Any, ...]]] = []
        self._thread = 0

    def _see(self, event: str, args: tuple[Any, ...]) -> None:
        if event.startswith(self.prefixes) and (self.all_threads or threading.get_ident() == self._thread):
            self.events.append((event, args))

    def __enter__(self) -> AuditRecorder:
        global _INSTALLED
        with _INSTALL_LOCK:
            if not _INSTALLED:
                sys.addaudithook(_hook)
                _INSTALLED = True
        self._thread = threading.get_ident()
        _ACTIVE.append(self)
        return self

    def __exit__(self, *exc: object) -> None:
        _ACTIVE.remove(self)

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.events]


# ── leak scans ──────────────────────────────────────────────────────────────────────────────


def exception_text(error: BaseException) -> str:
    """Everything printable about ``error``: ``str``, ``repr``, attributes, the formatted
    traceback, and the same for every exception it is chained to (visible or suppressed)."""
    parts: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        parts.append(str(current))
        parts.append(repr(current))
        parts.append("".join(traceback.format_exception(type(current), current, current.__traceback__)))
        parts.append(repr(vars(current)) if hasattr(current, "__dict__") else "")
        parts.append(repr(current.args))
        pending.extend([current.__cause__, current.__context__])
    return "\n".join(parts)


def leaks(text: str, markers: Iterable[str]) -> list[str]:
    """The markers (secrets) that occur in ``text``."""
    return [marker for marker in markers if marker and marker in text]


# ── the base case ───────────────────────────────────────────────────────────────────────────


def call(cluster: Any, method: str, path: str, body: Any = None, **kw: Any) -> Any:
    """One API call through the client's transport.

    The collections of ``cluster.apps`` and the rest are not merged yet, so the core is exercised
    through the one interface they will all use (``cluster._transport.request``). When the
    collections land, a later tester can swap this helper for public calls.
    """
    return cluster._transport.request(method, path, body, **kw)


def fast_backoff(seconds: float = 0.01) -> Any:
    """Shortens the SDK's 0.5/1/2/4 s retry waits for tests of retry *logic* (counts, keys, classes).
    The real waits are checked, unpatched, by the timing tests. A process-wide patch: use it as a
    ``with`` block around the calls only."""
    from unittest import mock

    from nabedra_container_apps import _transport

    return mock.patch.object(_transport, "BACKOFF_SECONDS", (seconds,) * 4)


def run_parallel(function: Any, cases: Iterable[Any], workers: int = 24) -> list[Any]:
    """``function(case)`` for every case on a thread pool; the result or the raised exception of
    each, in case order. For timing tests whose cases mostly wait."""
    from concurrent.futures import ThreadPoolExecutor

    def one(case: Any) -> Any:
        try:
            return function(case)
        except BaseException as error:  # noqa: BLE001 - the caller classifies it
            return error

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, list(cases)))


class FakeCase(unittest.TestCase):
    """A test case with a fresh ``FakeCluster`` and helpers to build clients for it."""

    fake: FakeCluster
    api_version = 3  # the admin API version the fake's handshake answers (``GET /v3/info``)

    def setUp(self) -> None:
        super().setUp()
        self.fake = self.new_fake()

    def new_fake(self, **kw: Any) -> FakeCluster:
        kw.setdefault("api_version", self.api_version)
        fake = FakeCluster(**kw)
        self.addCleanup(fake.stop)
        return fake

    def cluster(self, fake: FakeCluster | None = None, **kw: Any) -> Any:
        """A ``Cluster`` for ``fake`` (default: this case's fake), closed at cleanup."""
        from nabedra_container_apps import Cluster

        target = fake or self.fake
        client = Cluster(kw.pop("endpoint", target.endpoint), api_key=kw.pop("api_key", target.api_key.text), **kw)
        self.addCleanup(client.close)
        return client

    def warm(self, cluster: Any) -> None:
        """Does the handshake with a harmless read, so the next call starts from a known state."""
        self.fake.on("GET", "/v2/warm", {})
        call(cluster, "GET", "/v2/warm")
        self.assertEqual(len(self.fake.requests_to(self.fake.info_path)), 1)
