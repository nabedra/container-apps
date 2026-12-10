"""The ``nca_v1`` API key (wire: ``docs/api/v2.md`` §3).

``nca_v1.<base64url(metadata_json)>.<base64url(secret)>``: three parts, prefix exactly
``nca_v1``, base64url without padding (padding accepted). The metadata is a JSON object with
``version`` (1), ``cluster_id``, ``token_id`` and ``ca_certificate`` (PEM, or standard base64 of
DER). :meth:`ApiKey.parse` validates all of it locally, with no I/O, and builds the TLS context
that trusts only that CA.

The key text never stays in a plain ``str`` attribute: it is kept masked and unmasked only to
build an ``Authorization`` header, so neither ``repr`` of the key nor of anything reachable from
it shows the key, its secret or its metadata. Errors never echo the key.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import ssl
import sys

from ._json import NotJSON, decode
from .errors import ValidationError

__all__ = ["ApiKey"]

_PREFIX = "nca_v1"
_B64URL = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_B64STD = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_REDACT_MIN = 8


class _Sealed:
    """A string kept XOR-masked with a random pad; ``reveal()`` returns it. Its ``repr`` and
    its referents never show the value."""

    __slots__ = ("_pad", "_masked")

    def __init__(self, value: str) -> None:
        raw = value.encode("utf-8")
        self._pad = os.urandom(len(raw))
        self._masked = bytes(a ^ b for a, b in zip(raw, self._pad))

    def reveal(self) -> str:
        return bytes(a ^ b for a, b in zip(self._masked, self._pad)).decode("utf-8")

    def __repr__(self) -> str:
        return "<redacted>"


def _malformed(reason: str) -> ValidationError:
    return ValidationError(f"api_key is not a valid nca_v1 key: {reason}", path="api_key")


def _b64decode(text: str, *, urlsafe: bool) -> bytes | None:
    pattern = _B64URL if urlsafe else _B64STD
    if not pattern.fullmatch(text):
        return None
    body = text.rstrip("=")
    if len(body) % 4 == 1:
        return None
    padded = body + "=" * (-len(body) % 4)
    if urlsafe:
        padded = padded.replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return None


def _tls_context(cadata: str | bytes) -> ssl.SSLContext:
    """A client context that trusts only ``cadata``: TLS 1.2+, chain and host name/IP SAN
    verified, never the system store, no key log, strict X.509 where Python defaults to it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    if sys.version_info >= (3, 13):
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    ctx.load_verify_locations(cadata=cadata)
    return ctx


class ApiKey:
    """A parsed, validated ``nca_v1`` key. Private to the package.

    - ``cluster_id``, ``token_id``: from the metadata.
    - ``ca_certificate``: the metadata's CA text (PEM or base64 DER), public data.
    - :meth:`bearer`: the full key text for ``Authorization: Bearer``.
    - :meth:`tls_context`: the ``SSLContext`` that trusts only the key's CA.
    - :meth:`redact`: removes the key, its metadata part and its secret part from a text.
    """

    __slots__ = ("cluster_id", "token_id", "ca_certificate", "_ctx", "_key", "_parts")

    cluster_id: str
    token_id: str
    ca_certificate: str
    _ctx: ssl.SSLContext
    _key: _Sealed
    _parts: tuple[_Sealed, ...]

    def __init__(self) -> None:  # use ApiKey.parse
        raise TypeError("use ApiKey.parse(text)")

    @classmethod
    def parse(cls, value: object) -> ApiKey:
        """Parses ``value``; raises :class:`ValidationError` (``path`` ``"api_key"``) without
        echoing the key."""
        if not isinstance(value, str):
            raise ValidationError("api_key must be a string", path="api_key")
        text = value.strip()
        if not text:
            raise _malformed("it is empty")
        if not text.isascii():
            raise _malformed("it contains non-ASCII characters")
        parts = text.split(".")
        if len(parts) != 3:
            raise _malformed("it must have exactly three parts separated by '.'")
        prefix, meta_part, secret_part = parts
        if prefix != _PREFIX:
            raise _malformed("the prefix must be nca_v1")
        meta_raw = _b64decode(meta_part, urlsafe=True)
        if meta_raw is None:
            raise _malformed("the metadata part is not base64url")
        try:
            meta = decode(meta_raw)
        except NotJSON as error:
            raise _malformed(f"the metadata is not JSON: {error.reason}") from None
        if not isinstance(meta, dict):
            raise _malformed("the metadata is not a JSON object")
        version = meta.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version != 1:
            raise _malformed("the metadata version must be 1")
        fields: dict[str, str] = {}
        for name in ("cluster_id", "token_id", "ca_certificate"):
            field = meta.get(name)
            if not isinstance(field, str) or not field.strip():
                raise _malformed(f"the metadata has no {name}")
            fields[name] = field
        secret = _b64decode(secret_part, urlsafe=True)
        if not secret:
            raise _malformed("the secret part is empty or not base64url")

        ca_text = fields["ca_certificate"]
        cadata: str | bytes
        if ca_text.lstrip().startswith("-----BEGIN"):
            cadata = ca_text
        else:
            der = _b64decode("".join(ca_text.split()), urlsafe=False)
            if not der:
                raise _malformed("ca_certificate is neither PEM nor base64 DER")
            cadata = der
        try:
            ctx = _tls_context(cadata)
        except (ssl.SSLError, ValueError, TypeError):
            raise _malformed("ca_certificate is not a certificate") from None
        if ctx.cert_store_stats().get("x509", 0) < 1:
            raise _malformed("ca_certificate is not a certificate")

        key = object.__new__(cls)
        key.cluster_id = fields["cluster_id"]
        key.token_id = fields["token_id"]
        key.ca_certificate = ca_text
        key._ctx = ctx
        key._key = _Sealed(text)
        key._parts = tuple(_Sealed(p) for p in (meta_part, secret_part) if len(p) >= _REDACT_MIN)
        return key

    def bearer(self) -> str:
        """The key text, for the ``Authorization`` header only."""
        return self._key.reveal()

    def tls_context(self) -> ssl.SSLContext:
        """The client ``SSLContext`` trusting only the key's CA."""
        return self._ctx

    def redact(self, text: str) -> str:
        """``text`` with the key, its metadata part and its secret part replaced by ``***``."""
        if not text:
            return text
        for sealed in (self._key, *self._parts):
            value = sealed.reveal()
            if value in text:
                text = text.replace(value, "***")
        return text

    def __repr__(self) -> str:
        return f"ApiKey(cluster_id={self.cluster_id!r}, token_id={self.token_id!r}, key='nca_v1.***')"

    __str__ = __repr__

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("an API key cannot be pickled")
