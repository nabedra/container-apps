"""Helpers shared by the collection modules (private to the package).

Argument checks raise :class:`ValidationError` with the parameter name as ``path``; answers that
do not have the documented shape raise :class:`TransportError` with code ``"invalid_response"``,
as the result classes of ``status`` do (``errors._malformed_answer``). A malformed result of a
non-repeatable write raises :class:`UnknownOutcomeError` instead (:func:`written_result`).
"""

from __future__ import annotations

import re
import sys
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from functools import wraps
from types import FunctionType, TracebackType
from typing import Any, Callable, TypeVar, cast

from ._transport import Stream, Transport, retries_exhausted
from ._units import Timeout, invalid, ms_from_datetime, parse_duration_ms, parse_timeout
from ._version import __version__
from .errors import ContainerAppsError, TransportError, UnknownOutcomeError, ValidationError, _malformed_answer
from .specs import Job, _check_dns_label, _check_labels, _Spec
from .status import Log

__all__ = [
    "OPAQUE_ID",
    "LogStream",
    "check_dns_id",
    "check_flag",
    "check_limit",
    "check_opaque_id",
    "check_text",
    "duration_ms",
    "items_of",
    "label_query",
    "malformed",
    "masked",
    "newer_than_sdk",
    "object_of",
    "pause",
    "scrubbed",
    "spec_from_wire",
    "timeout_seconds",
    "timestamp_ms",
    "wait_until",
    "written_result",
]

_S = TypeVar("_S", bound=_Spec)
_R = TypeVar("_R")

# Server-issued IDs (machine, pod, run, token, deployment, volume, delivery): admin API v3.
OPAQUE_ID = re.compile(r"[A-Za-z0-9._:-]{1,255}")
_Call = TypeVar("_Call", bound=Callable[..., Any])
_Class = TypeVar("_Class", bound=type)


def scrubbed(call: _Call) -> _Call:
    """``call``, for a public entry point whose arguments or answer hold a secret (a secret
    value, a password, a private key, an API key, an issued token). An exception of any class
    (``KeyboardInterrupt`` too) that leaves it keeps its class, text, attributes, chain and
    traceback lines, but every frame below ``call`` in the tracebacks of the exception and of
    its ``__cause__`` / ``__context__`` chain has its local variables cleared, and the wrapper
    keeps none of the arguments: a crash reporter that records the locals of a kept exception
    finds no value. The frames of the caller are not touched, nor those of an exception the
    caller was already handling (it ends the ``__context__`` chain)."""

    @wraps(call)
    def scrub(*args: Any, **kwargs: Any) -> Any:
        handled = sys.exception()
        try:
            return call(*args, **kwargs)
        except BaseException as error:
            del args, kwargs
            seen = {id(handled)}
            chain: list[BaseException | None] = [error]
            while chain:
                current = chain.pop()
                if current is not None and id(current) not in seen:
                    seen.add(id(current))
                    traceback.clear_frames(current.__traceback__)  # skips this frame: still running
                    chain += (current.__cause__, current.__context__)
            raise

    return cast(_Call, scrub)


def masked(cls: _Class) -> _Class:
    """``cls`` (``Cluster`` or one of its collections) with every public method wrapped so that
    a :class:`ContainerAppsError` leaving it passes through ``Transport.mask_error`` of the
    instance's ``_transport``: an error raised by a call on a ``Cluster`` or a collection never
    carries the API key, whatever argument the caller gave it (a label key, an ID, a name) and
    whether the SDK or the daemon wrote the text. Errors the transport masked already are
    unchanged (masking twice changes nothing), and so is a text that holds no secret. The
    wrapper keeps none of the arguments once the error leaves, as :func:`scrubbed`."""

    def wrap(call: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(call)
        def mask(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return call(self, *args, **kwargs)
            except ContainerAppsError as error:
                del args, kwargs
                self._transport.mask_error(error)
                raise

        return mask

    for name, member in list(vars(cls).items()):
        if not name.startswith("_") and isinstance(member, FunctionType):
            setattr(cls, name, wrap(member))
    return cls


# ── arguments ───────────────────────────────────────────────────────────────────────────────


def check_dns_id(value: object, path: str) -> str:
    """An app ID, job ID, secret name, webhook name or volume name: a lowercase DNS label."""
    return _check_dns_label(value, path)


def check_opaque_id(value: object, path: str) -> str:
    """A server-issued ID: 1-255 characters of ``[A-Za-z0-9._:-]``, other than ``.`` and ``..``
    (they would name another path segment in the URL)."""
    if not isinstance(value, str) or OPAQUE_ID.fullmatch(value) is None or value in (".", ".."):
        raise invalid(path, "must be an ID issued by the cluster (1-255 characters of A-Z, a-z, 0-9, '.', '_', ':' and '-', not '.' or '..')")
    return value


def check_text(value: object, path: str, *, max_length: int = 1024) -> str:
    """A non-empty string without control characters (names, messages)."""
    if not isinstance(value, str) or not value:
        raise invalid(path, "must be a non-empty string")
    if len(value) > max_length:
        raise invalid(path, f"must be at most {max_length} characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise invalid(path, "must not contain control characters")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise invalid(path, "must be valid Unicode text (no lone surrogates)")
    return value


def check_flag(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise invalid(path, "must be True or False")
    return value


def check_limit(value: object, path: str = "limit") -> int | None:
    """``None`` or a positive integer."""
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise invalid(path, "must be a positive integer or None")
    return value


def label_query(labels: Mapping[str, str] | None, path: str = "labels") -> list[tuple[str, str]]:
    """The ``label=<key>=<value>`` query pairs of a label filter (admin API v3, all must match)."""
    checked = _check_labels(labels, path)
    return [("label", f"{key}={value}") for key, value in sorted(checked.items())]


def duration_ms(value: object, path: str) -> int:
    """A ``Duration`` string as integer milliseconds."""
    return parse_duration_ms(value, path=path)


def timeout_seconds(value: Timeout | None, path: str = "timeout") -> float | None:
    """A ``Timeout`` (``Duration`` or numeric seconds) as seconds; ``None`` means no deadline."""
    return parse_timeout(value, path=path)


def timestamp_ms(value: object, path: str) -> int:
    """A timezone-aware ``datetime`` as integer Unix milliseconds."""
    if not isinstance(value, datetime):
        raise invalid(path, "must be a timezone-aware datetime or None")
    return ms_from_datetime(value, path=path)


# ── answers ─────────────────────────────────────────────────────────────────────────────────


def malformed(what: str, reason: str, path: str | None = None) -> ContainerAppsError:
    """The error for an answer that does not have the documented shape."""
    return _malformed_answer(f"the cluster sent a malformed {what}: {reason}", path=path)


def newer_than_sdk(what: str, found: str) -> str:
    """The sentence for a declaration of the cluster (``job 'nightly'``) this SDK is too old for.
    Clusters update themselves and the package does not, so this is met in normal use."""
    return (f"the cluster's {what} has something this version of nabedra-container-apps ({__version__}) "
            f"doesn't know: {found}; update the package (pip install --upgrade nabedra-container-apps)")


def spec_from_wire(transport: Transport, cls: type[_S], data: Any, what: str) -> _S:
    """A declaration the server returned, read as ``cls.from_dict`` reads one except that fields
    this SDK does not know are left out (``_Spec._from_answer``) and kept by name, so that
    ``cluster.deploy()`` does not drop them from the cluster. One that this refuses is an
    ``invalid_response`` (``TransportError``), not a validation error of the caller: the cluster
    accepted it once, so it holds something newer than this SDK, and the message says so. It names
    the object, because a list with one such object fails as a whole: leaving it out would hide
    it. The message can quote server text (a cron expression), so it is masked."""
    if not isinstance(data, dict):
        raise malformed(what, "expected a JSON object")
    unknown: list[str] = []
    try:
        fields = dict(data)
        version = fields.pop("version", None)
        if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 0):
            raise malformed(what, "version must be a nonnegative integer", "version")
        metadata: dict[str, object] = {"version": version}
        if cls is Job:
            paused = fields.pop("paused", None)
            incarnation = fields.pop("incarnation", None)
            if paused is not None and not isinstance(paused, bool):
                raise malformed(what, "paused must be a boolean", "paused")
            if incarnation is not None and (type(incarnation) is not int or incarnation < 0):
                raise malformed(what, "incarnation must be a nonnegative integer", "incarnation")
            resolved = fields.pop("resolved_image", None)
            if resolved is not None and not isinstance(resolved, str):
                raise malformed(what, "resolved_image must be a string", "resolved_image")
            metadata.update(paused=paused, incarnation=incarnation, resolved_image=resolved)
        declaration = cls._from_answer(fields, unknown)
        declaration._set(**metadata, _left_out=tuple(unknown))
        return declaration
    except ValidationError as error:
        what = f"{cls.__name__.lower()} {data['id']!r}" if isinstance(data.get("id"), str) else what
        found = "; ".join([f"{', '.join(unknown)}: unknown field"] * bool(unknown) + [error.message])
        raise transport.mask_error(
            _malformed_answer(newer_than_sdk(what, found), path=unknown[0] if unknown else error.path)
        ) from None


def written_result(read: Callable[[], _R]) -> _R:
    """Reads the answer of a non-repeatable write with ``read()``.

    The write was answered, so it was applied, but a malformed result hides what it created.
    ``TransportError`` would tell the caller that calling again is safe, which for a
    non-repeatable write would create a second run, version or rollout, so a malformed result
    raises ``UnknownOutcomeError`` (check before repeating) with the same code, path and text.
    """
    try:
        return read()
    except TransportError as error:
        raise UnknownOutcomeError(
            f"{error.message}; the write was answered, but its result cannot be read: check before repeating it",
            code=error.code,
            request_id=error.request_id,
            status=error.status,
            path=error.path,
        ) from None


def items_of(values: Sequence[Any], read: Callable[[Any, str], _R]) -> list[_R]:
    """Reads every item of a list answer with ``read(item, path)`` (``path`` ``items[i]``)."""
    return [read(item, f"items[{index}]") for index, item in enumerate(values)]


def object_of(data: Any, what: str) -> dict[str, Any]:
    """The answer as a JSON object, or a malformed-answer error."""
    if not isinstance(data, dict):
        raise malformed(what, "expected a JSON object")
    return data


# ── waiting ─────────────────────────────────────────────────────────────────────────────────


def pause(transport: Transport, seconds: float) -> None:
    """Sleeps ``seconds`` in short slices; raises ``TransportError`` as soon as the client is
    closed, so a wait never outlives ``cluster.close()``."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if transport.closed:
            raise TransportError("the client is closed")
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


# The period of every wait: what is over is seen this long plus one request later at most, so a
# wait returns within 1 s of the end.
WAIT_POLL_SECONDS = 0.5
# After a poll whose own retries ran out, the next poll waits twice the period, then four
# times, ... at most this long (and never past the deadline).
WAIT_BACKOFF_MAX_SECONDS = 30.0


def wait_until(
    transport: Transport,
    poll: Callable[[float | None], _R | None],
    *,
    deadline: float | None,
    expired: Callable[[], ContainerAppsError],
    poll_first: bool = True,
) -> _R:
    """The loop of every wait (``wait_ready``, ``runs.wait``, ``drain``): calls ``poll(budget)``
    every ``WAIT_POLL_SECONDS`` until it returns something other than ``None``, and returns that.

    Before ``deadline`` (``time.monotonic()`` seconds; ``None``: none) the wait raises only for
    an answer waiting cannot change: ``poll`` raises its verdicts (failed, superseded, stopped),
    and every error of the request propagates (``NotFoundError``, ``AuthenticationError``,
    ``ForbiddenError``, any other answer, a malformed answer, a closed or unusable client) except
    one raised only because the request's retry budget ran out on transient failures
    (``retries_exhausted``: no answer, ``503``, ``504``). Such a poll is absorbed and the next
    one waits two periods, four periods, ... at most ``WAIT_BACKOFF_MAX_SECONDS``.
    When the deadline passes, raises ``expired()`` with the last transient error of the wait as
    its ``__cause__``. ``budget`` is the time left to the deadline (at least one period), so a
    poll never runs far past it. ``poll_first=False`` waits one period before the first poll.

    Verdicts and ``expired()`` quote wire fields (a deployment's or a drain's ``message``, a run's
    state), so every error the wait raises passes through ``transport.mask_error``.
    """
    last: ContainerAppsError | None = None
    failures = 0
    first = poll_first
    while True:
        if first:
            budget = None if deadline is None else max(deadline - time.monotonic(), WAIT_POLL_SECONDS)
            try:
                result = poll(budget)
            except ContainerAppsError as error:
                if transport.closed or not retries_exhausted(error):
                    transport.mask_error(error)
                    raise
                last = error
                failures += 1
            else:
                if result is not None:
                    return result
                failures = 0
        first = True
        delay = min(WAIT_POLL_SECONDS * 2 ** min(failures, 16), WAIT_BACKOFF_MAX_SECONDS)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise transport.mask_error(expired()) from last
            delay = min(delay, remaining)
        pause(transport, delay)


# ── log streams ─────────────────────────────────────────────────────────────────────────────


class LogStream(Iterator[Log]):
    """The iterator of ``apps.logs()`` and ``jobs.runs.logs()``: one :class:`Log` per line.

    It holds one HTTPS connection of its own. The connection is released when the server ends
    the stream, on the first error, on :meth:`close`, at the end of a ``with`` block, and when
    the iterator is garbage-collected. Logs are best effort: a broken connection raises
    ``TransportError`` and is not resumed.

    Every record of the answer is yielded in order (PYCOR-019): bytes of a line that are not
    UTF-8 read as U+FFFD and never end the iteration. A line that is not a record at all (not
    JSON once decoded that way, or JSON that is not a Log object) raises ``TransportError`` with
    code ``invalid_response`` after the records before it, and ends the iteration.
    """

    def __init__(self, stream: Stream) -> None:
        self._stream: Stream | None = stream

    def __iter__(self) -> LogStream:
        return self

    def __next__(self) -> Log:
        stream = self._stream
        if stream is None:
            raise StopIteration
        try:
            value = next(stream)
        except BaseException:
            self.close()
            raise
        try:
            return Log._from_wire(value)
        except ContainerAppsError:
            self.close()
            raise

    def close(self) -> None:
        """Releases the connection; idempotent and safe from any thread."""
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.close()

    def __enter__(self) -> LogStream:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - never raise from a finalizer
            pass

    def __repr__(self) -> str:
        return f"LogStream({'closed' if self._stream is None else 'open'})"
