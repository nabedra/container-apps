"""Committed cluster events: ``Event`` and the ``Watch`` stream (plan: ``cluster/webhooks.md``;
wire: ``docs/api/v2.md`` §12.1, §13.1, §15).

The same ``Event`` comes from ``cluster.watch()``, from ``webhook.verify()`` and, inside a handler
pod, from ``Event.from_env()``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, Sequence

from ._json import NotJSON, decode
from ._units import JSON, datetime_from_ms
from .errors import (
    ContainerAppsError,
    TransportError,
    UnavailableError,
    ValidationError,
    _malformed_answer,
)

if TYPE_CHECKING:
    from ._transport import Stream, Transport

__all__ = ["Event", "Watch"]

_MAX_TYPES = 64
_RECONNECT_ATTEMPTS = 30
_RECONNECT_WINDOW = 300.0
_RECONNECT_FIRST = 0.5
_RECONNECT_MAX = 5.0


@dataclass(frozen=True)
class Event:
    """A committed cluster event (§12.1). ``id`` equals ``cursor``; ``timestamp`` is aware UTC."""

    id: int
    cursor: int
    type: str
    timestamp: datetime
    cluster_id: str
    app_id: str | None
    machine_id: str | None
    data: JSON

    def __hash__(self) -> int:
        return hash((self.cluster_id, self.id))

    @classmethod
    def from_env(cls) -> Event:
        """The event of a handler pod, parsed from ``NCA_EVENT``. Raises ``ValidationError`` when
        the variable is missing, empty or not an event."""
        raw = os.environ.get("NCA_EVENT")
        if raw is None or not raw.strip():
            raise ValidationError("NCA_EVENT is not set", path="NCA_EVENT")
        try:
            data = decode(raw)
        except NotJSON as error:
            raise ValidationError(f"NCA_EVENT is not valid JSON: {error.reason}", path="NCA_EVENT") from None
        return cls._from_wire(data, path="NCA_EVENT")

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "event") -> Event:
        """An ``Event`` from its §12.1 JSON object; unknown fields are ignored. Raises
        ``ValidationError`` when ``data`` is not an event object."""
        if not isinstance(data, dict):
            raise ValidationError(f"{path}: an event must be a JSON object", path=path)

        def need_int(name: str) -> int:
            value = data.get(name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValidationError(f"{path}.{name}: must be a nonnegative integer", path=f"{path}.{name}")
            return value

        def need_str(name: str, *, nullable: bool) -> str | None:
            value = data.get(name)
            if value is None and nullable:
                return None
            if not isinstance(value, str):
                raise ValidationError(f"{path}.{name}: must be a string", path=f"{path}.{name}")
            return value

        event_id = need_int("id")
        cursor = need_int("cursor") if "cursor" in data else event_id
        event_type = need_str("type", nullable=False)
        cluster_id = need_str("cluster_id", nullable=False)
        payload = data.get("data")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValidationError(f"{path}.data: must be a JSON object", path=f"{path}.data")
        return cls(
            id=event_id,
            cursor=cursor,
            type=event_type or "",
            timestamp=datetime_from_ms(data.get("timestamp"), path=f"{path}.timestamp"),
            cluster_id=cluster_id or "",
            app_id=need_str("app_id", nullable=True),
            machine_id=need_str("machine_id", nullable=True),
            data=payload,
        )


class Watch:
    """The committed event stream of ``cluster.watch()`` (§13.1).

    Iterate it with ``for`` or ``async for``. Events arrive in cursor order, at least once; an
    event whose cursor was already yielded is never yielded again. After a transport
    interruption the watch reconnects to the same endpoint with the cursor of the last event it
    yielded (or the cursor the server named when the stream opened), waiting at most 5 s between
    attempts, and raises ``TransportError`` after 30 consecutive failed attempts or 5 minutes. A
    cursor older than the retained log raises ``CursorExpiredError``; it never skips ahead.
    ``close()`` (from any thread, idempotent) ends the iteration: ``StopIteration`` /
    ``StopAsyncIteration``. Closing the client raises ``TransportError`` from the iteration.
    Every error the iteration raises ends the watch: later calls raise ``StopIteration`` /
    ``StopAsyncIteration`` and open no connection.
    """

    def __init__(self, transport: Transport, events: Sequence[str] | None, cursor: int | None) -> None:
        self._transport = transport
        self._types = ",".join(events) if events else None
        self._last: int | None = cursor
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._stream: Stream | None = None
        self._deferred: ContainerAppsError | None = None
        self._pending: concurrent.futures.Future[Event | None] | None = None
        self._resume_known = cursor is not None
        self._breaks = 0  # stream ends or breaks since the last event
        try:
            self._open(retry=True)
        except ContainerAppsError as error:
            self._deferred = error

    @staticmethod
    def _check_args(events: object, cursor: object) -> tuple[list[str] | None, int | None]:
        if events is not None:
            if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
                raise ValidationError("events must be a sequence of event types or None", path="events")
            if len(events) > _MAX_TYPES:
                raise ValidationError(f"events may name at most {_MAX_TYPES} types", path="events")
            for index, item in enumerate(events):
                if (
                    not isinstance(item, str)
                    or not item
                    or not item.isascii()
                    or not item.isprintable()
                    or any(c in item for c in ", \t\r\n")
                ):
                    raise ValidationError(
                        f"events[{index}]: must be an event type or a 'prefix.*' pattern", path=f"events[{index}]"
                    )
        if cursor is not None and (not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0):
            raise ValidationError("cursor must be a nonnegative integer or None", path="cursor")
        return (list(events) if events is not None else None), cursor

    @property
    def cursor(self) -> int | None:
        """The cursor of the last event yielded (or the starting cursor)."""
        return self._last

    def _open(self, *, retry: bool) -> None:
        query: list[tuple[str, Any]] = [("follow", True)]
        if self._types:
            query.append(("types", self._types))
        if self._last is not None:
            query.append(("cursor", self._last))
        stream = self._transport.stream("/v2/events", query=query, retry=retry)
        if self._last is None:
            header = stream.headers.get("x-nca-event-cursor")
            if header is not None and header.strip().isdigit():
                self._last = int(header.strip())
                self._resume_known = True
        if self._closed.is_set():
            stream.close()
            return
        self._stream = stream

    def _drop_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.close()

    def _reconnect(self) -> None:
        """Reopens the stream after a break; raises when it cannot."""
        if not self._resume_known:
            raise TransportError(
                "the event stream broke before the server named a cursor; resuming could skip events"
            )
        if self._breaks >= 2:
            # The stream keeps ending without events: back off instead of reconnecting in a loop.
            self._pause(min(_RECONNECT_FIRST * 2 ** (self._breaks - 2), _RECONNECT_MAX))
        started = time.monotonic()
        failures = 0
        delay = _RECONNECT_FIRST
        while True:
            if self._closed.is_set():
                return
            if self._transport.closed:
                raise TransportError("the client is closed")
            failure: ContainerAppsError | None = None
            try:
                self._open(retry=False)
                return
            except (TransportError, UnavailableError) as error:
                if error.code == "incompatible_api":
                    raise  # the client is unusable; reconnecting cannot help
                failure = error
            failures += 1
            if failures >= _RECONNECT_ATTEMPTS or time.monotonic() - started >= _RECONNECT_WINDOW:
                raise TransportError(
                    f"the event stream could not reconnect after {failures} attempt(s): {failure.message}"
                )
            self._pause(delay)
            delay = min(delay * 2, _RECONNECT_MAX)

    def _pause(self, seconds: float) -> None:
        """Sleeps ``seconds`` plus 0-20 % jitter; returns early when the watch or client closes."""
        end = time.monotonic() + seconds * (1 + random.uniform(0, 0.2))
        while not self._closed.is_set() and not self._transport.closed and time.monotonic() < end:
            self._closed.wait(min(0.1, max(0.0, end - time.monotonic())))

    def _next_event(self) -> Event | None:
        """The next event, or ``None`` once closed."""
        with self._lock:
            if self._deferred is not None:
                error, self._deferred = self._deferred, None
                if (
                    isinstance(error, (TransportError, UnavailableError))
                    and error.code != "incompatible_api"
                    and not self._transport.closed
                ):
                    self._reconnect_or_raise(error)
                else:
                    self._fail()
                    raise error
            while True:
                if self._closed.is_set():
                    self._drop_stream()
                    return None
                if self._transport.closed:
                    self._fail()
                    raise TransportError("the client is closed")
                stream = self._stream
                if stream is None:
                    self._resume()
                    continue
                value: Any = None
                broken: ContainerAppsError | None = None
                ended = False
                try:
                    value = next(stream)
                except StopIteration:
                    ended = True
                except ContainerAppsError as error:
                    if isinstance(error, TransportError) and stream.broken:
                        broken = error
                    else:
                        self._fail()
                        raise
                if ended or broken is not None:
                    self._stream = None
                    stream.close()
                    self._breaks += 1
                    if self._closed.is_set():
                        return None
                    if self._transport.closed:
                        self._fail()
                        raise TransportError("the client is closed")
                    self._resume()
                    continue
                if not isinstance(value, dict) or "id" not in value:
                    continue  # not an event line
                event_or_error: Event | ContainerAppsError
                try:
                    event_or_error = Event._from_wire(value)
                except ValidationError as error:
                    event_or_error = _malformed_answer(
                        f"the event stream sent a malformed event: {error.message}", path=error.path
                    )
                if isinstance(event_or_error, ContainerAppsError):
                    self._fail()
                    raise event_or_error
                if self._last is not None and event_or_error.id <= self._last:
                    continue  # already yielded before a reconnect
                self._last = event_or_error.id
                self._resume_known = True
                self._breaks = 0
                return event_or_error

    def _reconnect_or_raise(self, error: ContainerAppsError) -> None:
        if not self._resume_known:
            self._fail()
            raise error
        self._resume()

    def _resume(self) -> None:
        """Reconnects after a break. Every error it raises is terminal (``CursorExpiredError``
        from the reconnect, ``TransportError`` after the reconnect budget, an incompatible or
        closed client...): the watch is finished before the error is raised, so later ``next()``
        calls raise ``StopIteration`` and never open another connection."""
        try:
            self._reconnect()
        except ContainerAppsError:
            self._fail()
            raise

    def _fail(self) -> None:
        self._closed.set()
        self._drop_stream()

    # ── sync iteration ──────────────────────────────────────────────────────────────────────
    def __iter__(self) -> Watch:
        return self

    def __next__(self) -> Event:
        pending = self._pending
        if pending is not None:
            self._pending = None
            event = pending.result()
        else:
            event = self._next_event()
        if event is None:
            raise StopIteration
        return event

    # ── async iteration ─────────────────────────────────────────────────────────────────────
    def __aiter__(self) -> Watch:
        return self

    async def __anext__(self) -> Event:
        pending = self._pending
        if pending is None:
            pending = concurrent.futures.Future()
            self._pending = pending
            threading.Thread(target=self._fill, args=(pending,), name="nca-watch", daemon=True).start()
        # A cancelled await leaves the event in ``_pending`` for the next call: nothing is lost.
        event = await asyncio.shield(asyncio.wrap_future(pending))
        if self._pending is pending:
            self._pending = None
        if event is None:
            raise StopAsyncIteration
        return event

    def _fill(self, future: concurrent.futures.Future[Event | None]) -> None:
        try:
            future.set_result(self._next_event())
        except BaseException as error:  # handed to the awaiting coroutine
            future.set_exception(error)

    # ── closing ─────────────────────────────────────────────────────────────────────────────
    def close(self) -> None:
        """Ends the watch and releases its connection; idempotent, safe from any thread."""
        self._closed.set()
        stream = self._stream
        if stream is not None:
            stream.close()
        if self._lock.acquire(blocking=False):
            try:
                self._drop_stream()
            finally:
                self._lock.release()

    def __enter__(self) -> Watch:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def __repr__(self) -> str:
        state = "closed" if self._closed.is_set() else "open"
        return f"Watch(cursor={self._last!r}, {state})"
