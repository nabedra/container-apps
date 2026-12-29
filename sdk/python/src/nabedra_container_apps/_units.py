"""Units and shared type aliases (wire: ``docs/api/v3.md``).

The spec and result modules import exactly these names:

- ``parse_size(value, *, path="") -> int``: a ``Size`` string or integer bytes to bytes.
- ``format_size(n) -> str``: bytes to the canonical size string.
- ``parse_duration_ms(value, *, path="", zero=False) -> int``: a ``Duration`` string to milliseconds.
- ``format_duration(ms) -> str``: milliseconds to the largest exact ``Duration`` string.
- ``parse_timeout(value, *, path="") -> float | None``: a ``Timeout`` to seconds.
- ``datetime_from_ms(ms, *, path="") -> datetime`` / ``ms_from_datetime(dt, *, path="") -> int``:
  wire timestamps (integer Unix milliseconds) to and from timezone-aware UTC ``datetime``.

Every parser raises :class:`ValidationError` whose ``path`` is the given ``path`` and whose
message is ``"<path>: <reason>"`` (just ``<reason>`` when ``path`` is empty). Booleans are never
accepted as numbers. No function here does any I/O.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Any, Union

from .errors import ValidationError

__all__ = [
    "Duration",
    "Timeout",
    "Size",
    "JSONValue",
    "JSON",
    "parse_size",
    "format_size",
    "parse_duration_ms",
    "format_duration",
    "parse_timeout",
    "datetime_from_ms",
    "ms_from_datetime",
    "invalid",
]

# ── type aliases of the plan's signature conventions ────────────────────────────────────────
Duration = Union[str, int, float, timedelta]
"""``"30s"``, ``"5m"``, ``"2h"``: ``<int><unit>`` with units ``ms s m h d``."""
Timeout = Duration
"""A ``Duration`` string or numeric seconds."""
Size = Union[str, int]
"""``"512Mi"``, ``"2Gi"``: ``<number><unit>`` with binary (``Ki``..``Pi``) or decimal units."""
JSONValue = Any
"""A JSON-compatible value."""
JSON = dict[str, Any]
"""A JSON object."""

_I64_MAX = 2**63 - 1

_SIZE = re.compile(r"([0-9]+)(?:\.([0-9]+))?(Ki|Mi|Gi|Ti|Pi|K|k|M|G|T|P)?")
_SIZE_FACTOR = {
    None: 1,
    "K": 10**3,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
    "Pi": 2**50,
}
_CANONICAL_SIZE = (("Pi", 2**50), ("Ti", 2**40), ("Gi", 2**30), ("Mi", 2**20), ("Ki", 2**10))

_DURATION = re.compile(r"([0-9]+)(ms|s|m|h|d)")
_DURATION_MS = {"ms": 1, "s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
_CANONICAL_DURATION = (("d", 86_400_000), ("h", 3_600_000), ("m", 60_000), ("s", 1_000))

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def invalid(path: str, reason: str) -> ValidationError:
    """A ``ValidationError`` for ``path`` with the message form ``"<path>: <reason>"``."""
    return ValidationError(f"{path}: {reason}" if path else reason, path=path or None)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_size(value: object, *, path: str = "") -> int:
    """Bytes from a ``Size`` string (``"512Mi"``, ``"1.5Gi"``, ``"1G"``, ``"1024"``) or an integer.

    The result must be a positive whole number of bytes that fits a signed 64-bit integer.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        n = value
    elif isinstance(value, str):
        match = _SIZE.fullmatch(value)
        if match is None:
            raise invalid(path, "must be a size such as \"512Mi\", \"2Gi\", \"1G\" or a number of bytes")
        whole, fraction, unit = match.groups()
        if len(whole) > 1024 or (fraction and len(fraction) > 1024):
            raise invalid(path, "is too large")
        number = Fraction(int(whole))
        if fraction:
            number += Fraction(int(fraction), 10 ** len(fraction))
        exact = number * _SIZE_FACTOR[unit]
        if exact.denominator != 1:
            raise invalid(path, "must be a whole number of bytes")
        n = int(exact)
    else:
        raise invalid(path, "must be a size string such as \"512Mi\" or an integer number of bytes")
    if n <= 0:
        raise invalid(path, "must be positive")
    if n > _I64_MAX:
        raise invalid(path, "is too large")
    return n


def format_size(n: int) -> str:
    """The canonical size string of ``n`` bytes (admin API v3): the largest of ``Pi Ti Gi Mi Ki``
    that divides ``n`` exactly, else plain digits (``3221225472`` -> ``"3Gi"``, ``1000`` ->
    ``"1000"``, ``0`` -> ``"0"``)."""
    if not _is_int(n) or n < 0:
        raise invalid("", "a size must be a nonnegative integer number of bytes")
    if n == 0:
        return "0"
    for unit, factor in _CANONICAL_SIZE:
        if n % factor == 0:
            return f"{n // factor}{unit}"
    return str(n)


def parse_duration_ms(value: object, *, path: str = "", zero: bool = False) -> int:
    """Exact milliseconds from a duration string, numeric seconds or timedelta. ``zero``: 0 is one too."""
    if isinstance(value, timedelta):
        if value.microseconds % 1000:
            raise invalid(path, "must be a whole number of milliseconds")
        ms = (value.days * 86400 + value.seconds) * 1000 + value.microseconds // 1000
    elif isinstance(value, (float, int)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise invalid(path, "must be finite")
        if abs(value) > _I64_MAX:
            raise invalid(path, "is too large")
        exact = Fraction(str(value)) * 1000
        if exact.denominator != 1:
            raise invalid(path, "must be a whole number of milliseconds")
        ms = int(exact)
    elif isinstance(value, str) and (match := _DURATION.fullmatch(value)):
        if len(match.group(1)) > 1024:
            raise invalid(path, "is too large")
        ms = int(match.group(1)) * _DURATION_MS[match.group(2)]
    else:
        raise invalid(path, "must be a duration such as '30s', numeric seconds or a timedelta")
    if ms < 0 or (ms == 0 and not zero):
        raise invalid(path, "must be positive")
    if ms > _I64_MAX:
        raise invalid(path, "is too large")
    return ms


def format_duration(ms: int) -> str:
    """The ``Duration`` string of ``ms`` in the largest exact unit (``300000`` -> ``"5m"``,
    ``1500`` -> ``"1500ms"``)."""
    if not _is_int(ms) or ms < 0:
        raise invalid("", "a duration must be a nonnegative integer number of milliseconds")
    if ms == 0:
        return "0ms"
    for unit, factor in _CANONICAL_DURATION:
        if ms % factor == 0:
            return f"{ms // factor}{unit}"
    return f"{ms}ms"


def parse_timeout(value: object, *, path: str = "") -> float | None:
    """Seconds from a ``Timeout``: a ``Duration`` string or positive finite numeric seconds.

    ``None`` stays ``None`` (no deadline); callers that require a deadline reject it themselves.
    """
    return None if value is None else parse_duration_ms(value, path=path) / 1000.0


def datetime_from_ms(ms: object, *, path: str = "") -> datetime:
    """A timezone-aware UTC ``datetime`` from integer Unix milliseconds, exact to the millisecond."""
    if not isinstance(ms, int) or isinstance(ms, bool):
        raise invalid(path, "must be an integer Unix timestamp in milliseconds")
    try:
        return _EPOCH + timedelta(0, 0, 0, ms)  # milliseconds, positional: the cheaper call
    except OverflowError:
        raise invalid(path, "is out of range") from None


def ms_from_datetime(dt: object, *, path: str = "") -> int:
    """Integer Unix milliseconds from a timezone-aware ``datetime`` (naive values are refused)."""
    if not isinstance(dt, datetime):
        raise invalid(path, "must be a datetime")
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise invalid(path, "must be timezone-aware")
    delta = dt - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000
