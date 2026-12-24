"""Sizes as events write them ("512Mi", "10Gi") and as people read them."""

from __future__ import annotations

import math
import re

MIB = 1024**2
GIB = 1024**3
_UNITS = {"": 1, "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4, "P": 1000**5,
          "Ki": 1024, "Mi": MIB, "Gi": GIB, "Ti": 1024**4, "Pi": 1024**5}
_SIZE = re.compile(r"(\d+(?:\.\d+)?)([KMGTP]i?)?")


def bytes_of(size: str | int | None) -> int:
    """A size as bytes; nothing is 0."""
    if not size:
        return 0
    found = _SIZE.fullmatch(str(size).strip())
    if found is None:
        raise ValueError(f"{size!r} is not a size")
    return int(float(found[1]) * _UNITS[found[2] or ""])


def gib_up(size: int) -> int:
    """Whole GiB, rounded up, at least 1: how AWS counts disks."""
    return max(1, math.ceil(size / GIB))


def readable(size: int) -> str:
    """"16 GiB", "1.5 GiB" or "300 MiB"."""
    if size >= GIB:
        return f"{size / GIB:.1f}".rstrip("0").rstrip(".") + " GiB"
    return f"{math.ceil(size / MIB)} MiB"
