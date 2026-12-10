"""Helpers shared by the collection modules (private to the package).

Argument checks raise :class:`ValidationError` with the parameter name as ``path``; answers that
do not have the documented shape raise :class:`TransportError` with code ``"invalid_response"``,
as the result classes of ``status`` do (``errors._malformed_answer``). A malformed result of a
non-repeatable write raises :class:`UnknownOutcomeError` instead (:func:`written_result`).
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from types import TracebackType
from typing import Any, Callable, TypeVar

from ._transport import Stream, Transport
from ._units import Timeout, invalid, ms_from_datetime, parse_duration_ms, parse_timeout
from .errors import ContainerAppsError, TransportError, UnknownOutcomeError, ValidationError, _malformed_answer
from .specs import _check_dns_label, _check_labels, _Spec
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
    "object_of",
    "pause",
    "spec_from_wire",
    "timeout_seconds",
    "timestamp_ms",
    "written_result",
]

_S = TypeVar("_S", bound=_Spec)
_R = TypeVar("_R")

# Server-issued IDs (machine, pod, run, token, deployment, volume, delivery): v2.md §1.
OPAQUE_ID = re.compile(r"[A-Za-z0-9._:-]{1,255}")


# ── arguments ───────────────────────────────────────────────────────────────────────────────


def check_dns_id(value: object, path: str) -> str:
    """An app ID, cron ID, secret name, webhook name or volume name: a lowercase DNS label."""
    return _check_dns_label(value, path)


def check_opaque_id(value: object, path: str) -> str:
    """A server-issued ID: 1-255 characters of ``[A-Za-z0-9._:-]``."""
    if not isinstance(value, str) or OPAQUE_ID.fullmatch(value) is None:
        raise invalid(path, "must be an ID issued by the cluster (1-255 characters of A-Z, a-z, 0-9, '.', '_', ':' and '-')")
    return value


def check_text(value: object, path: str, *, max_length: int = 1024) -> str:
    """A non-empty string without control characters (connection IDs, registry hosts, messages)."""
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
    """The ``label=<key>=<value>`` query pairs of a label filter (v2.md §1, all must match)."""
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


def spec_from_wire(cls: type[_S], data: Any, what: str) -> _S:
    """A declaration the server returned, read with ``cls.from_dict``. A server answer that
    ``from_dict`` refuses is a malformed answer (``TransportError``), not a validation error of
    the caller."""
    if not isinstance(data, dict):
        raise malformed(what, "expected a JSON object")
    try:
        return cls.from_dict(data)
    except ValidationError as error:
        raise malformed(what, error.message, error.path) from None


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


# ── log streams ─────────────────────────────────────────────────────────────────────────────


class LogStream(Iterator[Log]):
    """The iterator of ``apps.logs()`` and ``crons.runs.logs()``: one :class:`Log` per line.

    It holds one HTTPS connection of its own. The connection is released when the server ends
    the stream, on the first error, on :meth:`close`, at the end of a ``with`` block, and when
    the iterator is garbage-collected. Logs are best effort: a broken connection raises
    ``TransportError`` and is not resumed.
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
