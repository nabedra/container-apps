"""Durations, sizes and names, parsed exactly as the daemon parses them (``types.rs``)."""

from __future__ import annotations

import re
from typing import Union

__all__ = ["parse_duration", "parse_size", "is_valid_name"]

_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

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
    return isinstance(name, str) and bool(_NAME.match(name))


def parse_duration(value: Union[str, int, float]) -> float:
    """``"10s"``, ``"5m"``, ``"1h"``, ``"250ms"``, ``"2d"`` to seconds. A bare number is seconds."""
    if isinstance(value, bool):
        raise ValueError(f"bad duration {value!r}")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"bad duration {value!r}")
        return float(value)
    if not isinstance(value, str):
        raise ValueError(f"bad duration {value!r}")
    s = value.strip()
    i = 0
    while i < len(s) and s[i].isascii() and s[i].isdigit():
        i += 1
    num, unit = s[:i], s[i:]
    if not num or unit not in _DURATION_MS:
        raise ValueError(f"bad duration {value!r}")
    return int(num) * _DURATION_MS[unit] / 1000.0


def parse_size(value: Union[str, int]) -> int:
    """``"512Mi"``, ``"8Gi"``, ``"1G"``, ``"1024"`` to bytes."""
    if isinstance(value, bool):
        raise ValueError(f"bad size {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"bad size {value!r}")
        return value
    if not isinstance(value, str):
        raise ValueError(f"bad size {value!r}")
    s = value.strip()
    i = 0
    while i < len(s) and s[i].isascii() and (s[i].isdigit() or s[i] == "."):
        i += 1
    num, unit = s[:i], s[i:]
    if unit not in _SIZE_MULT:
        raise ValueError(f"bad size {value!r}")
    try:
        n = float(num)
    except ValueError:
        raise ValueError(f"bad size {value!r}") from None
    if not n >= 0.0:
        raise ValueError(f"bad size {value!r}")
    return int(n * _SIZE_MULT[unit])
