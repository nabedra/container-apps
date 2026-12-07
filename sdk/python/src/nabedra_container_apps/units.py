"""Durations, sizes and names, parsed exactly as the daemon parses them (``types.rs``)."""

from __future__ import annotations

import math
import re
from typing import Union

from .errors import ValidationError

__all__ = ["parse_duration", "parse_size", "is_valid_name"]

_NAME = re.compile(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?")

_DURATION_MS = {"ms": 1, "s": 1_000, "": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}

_SIZE_MULT = {
    "": 1.0,
    "K": 1e3,
    "k": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "Ki": 1024.0,
    "Mi": 1024.0**2,
    "Gi": 1024.0**3,
    "Ti": 1024.0**4,
}


def is_valid_name(name: object) -> bool:
    """A resource name: a DNS label, lower-case letters, digits and ``-``, at most 63 chars."""
    return isinstance(name, str) and bool(_NAME.fullmatch(name))


def parse_duration(value: Union[str, int, float]) -> float:
    """``"10s"``, ``"5m"``, ``"1h"``, ``"250ms"``, ``"2d"`` to seconds. A bare number is seconds."""
    if isinstance(value, bool):
        raise ValidationError("bad duration")
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except OverflowError:
            raise ValidationError("duration is too large") from None
        if not math.isfinite(seconds) or seconds < 0:
            raise ValidationError("bad duration")
        return seconds
    if not isinstance(value, str):
        raise ValidationError("bad duration")
    s = value.strip()
    i = 0
    while i < len(s) and s[i].isascii() and s[i].isdigit():
        i += 1
    num, unit = s[:i], s[i:]
    if not num or unit not in _DURATION_MS:
        raise ValidationError("bad duration")
    try:
        return int(num) * _DURATION_MS[unit] / 1000.0
    except (ValueError, OverflowError):
        raise ValidationError("duration is too large") from None


def parse_size(value: Union[str, int]) -> int:
    """``"512Mi"``, ``"8Gi"``, ``"1G"``, ``"1024"`` to bytes."""
    if isinstance(value, bool):
        raise ValidationError("bad size")
    if isinstance(value, int):
        if value < 0:
            raise ValidationError("bad size")
        return value
    if not isinstance(value, str):
        raise ValidationError("bad size")
    s = value.strip()
    i = 0
    while i < len(s) and s[i].isascii() and (s[i].isdigit() or s[i] == "."):
        i += 1
    num, unit = s[:i], s[i:]
    if unit not in _SIZE_MULT:
        raise ValidationError("bad size")
    try:
        n = float(num) * _SIZE_MULT[unit]
    except ValueError:
        raise ValidationError("bad size") from None
    if not math.isfinite(n) or n < 0:
        raise ValidationError("bad size")
    return int(n)
