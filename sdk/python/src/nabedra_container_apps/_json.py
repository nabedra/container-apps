"""The package's one JSON decoder (private).

Every JSON text the SDK reads from outside goes through :func:`decode`: answer bodies and NDJSON
stream lines (``_transport``, through :func:`decode_at`, which gives the same values and
errors), webhook bodies (``webhook.verify``), ``NCA_EVENT``
(``Event.from_env``) and the API key's metadata (``_key``). Input that is not a JSON text, of
any kind, raises :class:`NotJSON` and nothing else: bytes that are not UTF-8, a syntax error,
``NaN``/``Infinity`` (not JSON), an integer longer than the interpreter converts, or nesting
deeper than the interpreter can recurse. Each caller maps :class:`NotJSON` to its own documented
error, so a broken or hostile peer gets the same error as any other malformed input.
"""

from __future__ import annotations

import json
from typing import Any, NoReturn

__all__ = ["NotJSON", "decode", "decode_at"]


class NotJSON(Exception):
    """The input is not a JSON text. ``reason`` says why without echoing the input."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _refuse_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not JSON")


_DECODER = json.JSONDecoder(parse_constant=_refuse_constant)


def decode(data: bytes | bytearray | str) -> Any:
    """The decoded value of one JSON text (surrounding whitespace allowed). Raises
    :class:`NotJSON` for anything else."""
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        return _DECODER.decode(text)
    except UnicodeDecodeError:
        raise NotJSON("it is not UTF-8") from None
    except RecursionError:
        raise NotJSON("it is nested too deeply") from None
    except ValueError:
        raise NotJSON("it is not valid JSON") from None


def decode_at(text: str, start: int, end: int) -> Any:
    """``decode(text[start:end])``, without copying the slice when it holds one value followed
    by nothing but JSON whitespace (a line of a block of NDJSON lines). Anything else takes
    :func:`decode`, so the value and the errors are the same."""
    try:
        value, stop = _DECODER.raw_decode(text, start)  # refuses leading whitespace
    except (ValueError, RecursionError):
        return decode(text[start:end])
    if stop != end and (stop > end or text[stop:end].strip(" \t\n\r")):
        return decode(text[start:end])
    return value
