"""Verifying webhook deliveries (plan: ``cluster/webhooks.md``; wire: ``docs/api/v3.md`` §14).

A delivery of a ``Webhook`` or of the ``UsageWebhook`` carries ``X-NCA-Signature: t=<unix
ms>,v1=<hex>[,v1=<hex>...]`` where ``v1 = lowercase hex(HMAC-SHA256(key = UTF-8 bytes of the
secret value, msg = ASCII(t) + "." + raw body))``. :func:`verify` reads an event,
:func:`verify_usage` a batch of usage records; neither needs a network, file or thread.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from typing import Any, Mapping

from ._common import scrubbed
from ._json import NotJSON, decode
from ._units import Duration, parse_timeout
from .errors import AuthenticationError, TransportError, ValidationError
from .events import Event
from .status import UsageBatch

__all__ = ["verify", "verify_usage"]

_SIGNATURE_HEADER = "x-nca-signature"
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _header_values(headers: Mapping[str, str], name: str) -> list[str]:
    items: Any
    try:
        items = headers.items()
    except AttributeError:
        raise ValidationError("headers must be a mapping of header names to values", path="headers") from None
    values: list[str] = []
    try:
        for key, value in items:
            if isinstance(key, str) and key.lower() == name and isinstance(value, str):
                values.append(value)
    except (TypeError, ValueError):  # items() that are not (name, value) pairs
        raise ValidationError("headers must be a mapping of header names to values", path="headers") from None
    return values


def _utf8(value: str, path: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate; the message never echoes the value
        raise ValidationError(f"{path} must be text that can be encoded as UTF-8", path=path) from None


def _signed_json(body: object, headers: Mapping[str, str], secret: object, max_skew: object) -> Any:
    """The decoded JSON of a genuine, fresh delivery: the checks :func:`verify` and
    :func:`verify_usage` share, in their order (arguments, signature, then the body as JSON)."""
    if not isinstance(secret, str) or not secret:
        raise ValidationError("secret must be a non-empty string", path="secret")
    key = _utf8(secret, "secret")
    if isinstance(body, str):
        raw = _utf8(body, "body")
    elif isinstance(body, (bytes, bytearray, memoryview)):
        raw = bytes(body)
    else:
        raise ValidationError("body must be the raw request body as bytes", path="body")
    skew_seconds = parse_timeout(max_skew, path="max_skew")
    if skew_seconds is None:
        raise ValidationError("max_skew: must be a duration", path="max_skew")
    skew_ms = int(skew_seconds * 1000)

    header = ",".join(_header_values(headers, _SIGNATURE_HEADER))
    if not header:
        raise AuthenticationError("the delivery has no X-NCA-Signature header")
    timestamp: str | None = None
    signatures: list[str] = []
    for part in header.split(","):
        part = part.strip()
        if not part:
            continue
        name, eq, value = part.partition("=")
        name = name.strip()
        value = value.strip()
        if not eq:
            raise AuthenticationError("the X-NCA-Signature header is malformed")
        if name == "t":
            if timestamp is not None or not value.isascii() or not value.isdigit() or len(value) > 19:
                raise AuthenticationError("the X-NCA-Signature timestamp is malformed")
            timestamp = value
        elif name == "v1":
            if not _HEX64.fullmatch(value.lower()):
                raise AuthenticationError("an X-NCA-Signature v1 signature is malformed")
            signatures.append(value.lower())
    if timestamp is None:
        raise AuthenticationError("the X-NCA-Signature header has no timestamp")
    if not signatures:
        raise AuthenticationError("the X-NCA-Signature header has no v1 signature")

    now_ms = time.time_ns() // 1_000_000
    if abs(now_ms - int(timestamp)) > skew_ms:
        raise AuthenticationError("the delivery's timestamp is outside the allowed clock skew")

    expected = hmac.new(key, timestamp.encode("ascii") + b"." + raw, hashlib.sha256).hexdigest()
    del key
    matched = False
    for candidate in signatures:
        if hmac.compare_digest(candidate, expected):
            matched = True
    del expected
    if not matched:
        raise AuthenticationError("the delivery's signature does not match")

    try:
        return decode(raw)
    except NotJSON as error:
        raise ValidationError(f"the delivery body is not JSON: {error.reason}", path="body") from None


@scrubbed
def verify(
    body: bytes,
    headers: Mapping[str, str],
    *,
    secret: str,
    max_skew: Duration = "5m",
) -> Event:
    """The ``Event`` of a genuine, fresh webhook delivery.

    ``body`` is the raw request body (``bytes``; a ``str`` is taken as its UTF-8 encoding),
    ``headers`` any mapping of header names (matched case-insensitively) to values, ``secret``
    the signing secret's value and ``max_skew`` the largest accepted distance between the
    signature's timestamp and the local clock, in either direction (a ``Duration`` or numeric
    seconds). Raises ``AuthenticationError`` when the signature header is missing or malformed,
    the timestamp is too far off or no ``v1`` signature matches; the signature is checked before
    the body is parsed. Raises ``ValidationError`` for an empty secret, bad arguments, or a
    validly signed body that is not an event.
    """
    return Event._from_wire(_signed_json(body, headers, secret, max_skew), path="body")


@scrubbed
def verify_usage(
    body: bytes,
    headers: Mapping[str, str],
    *,
    secret: str,
    max_skew: Duration = "5m",
) -> UsageBatch:
    """The ``UsageBatch`` of a genuine, fresh delivery of the ``UsageWebhook``.

    The arguments, the signature check and the errors are those of :func:`verify`:
    ``AuthenticationError`` when the signature is missing, malformed, too old or does not match,
    and ``ValidationError`` for an empty secret, bad arguments, or a validly signed body that is
    not a usage batch. A retried batch has the same ``id`` and the same bytes: deduplicate on
    ``batch.id``. Usage names this SDK does not know are kept in ``UsageRecord.usage``.
    """
    data = _signed_json(body, headers, secret, max_skew)
    try:
        return UsageBatch._from_wire(data, path="body")
    except TransportError as error:
        # The reader reports a malformed answer ("the cluster sent a malformed <what>: <path>:
        # <reason>"); here the body is the caller's input, as for ``verify``.
        detail = error.message.partition(": ")[2]
        raise ValidationError(f"the delivery body is not a usage batch: {detail}", path=error.path) from None
