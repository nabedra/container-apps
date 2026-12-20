"""The ``nca_v1`` API key (wire: ``docs/api/v3.md`` §3).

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
import json
import os
import re
import ssl
import sys
from collections.abc import Iterable
from urllib.parse import quote

from ._json import NotJSON, decode
from .errors import ValidationError

__all__ = ["ApiKey", "components", "mask"]

_PREFIX = "nca_v1"
_JOIN_PREFIX = "ncaj_"
_BEARER_PREFIX = "nca_tok_"
_B64URL = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_B64STD = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_REDACT_MIN = 8
_MASK = "***"
# How many times a secret can be JSON-escaped where the SDK finds it: once in the request body
# the SDK sends, twice when a peer quotes that body as a string in its error, three times when
# that error is itself quoted from raw response text (a proxy or wrapper reporting an upstream
# answer). Each level escapes both ways (``\uXXXX`` and literal non-ASCII), so every mix is
# covered.
_ESCAPE_DEPTH = 3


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


def _secret_part(part: str) -> list[str]:
    """A base64url secret part, the hex (lower and upper case) and the standard base64 of its
    bytes."""
    secret = _b64decode(part, urlsafe=True)
    if not secret:
        return [part]
    return [part, secret.hex(), secret.hex().upper(), base64.b64encode(secret).decode("ascii")]


def components(text: str) -> list[str]:
    """The pieces of a credential that are secret on their own, so that an echo of one piece is
    masked like the whole: for an ``nca_v1`` key its metadata part, its secret part and the hex
    (lower and upper case) and standard base64 of the secret bytes; for an ``ncaj_`` join token
    its base64url payload and the bearer inside it; for a bearer ``nca_tok_<id>_<secret>`` (alone
    or inside a join token) its secret and the same hex and base64 of the secret bytes. Any
    other text has none. Pieces shorter than 8 characters are left out, base64 padding is
    dropped."""
    text = text.strip()
    pieces: list[str] = []
    bearer = text if text.startswith(_BEARER_PREFIX) else None
    if text.startswith(_PREFIX + "."):
        parts = text.split(".")
        if len(parts) == 3:
            pieces += [parts[1], *_secret_part(parts[2])]
    elif text.startswith(_JOIN_PREFIX):
        payload = text[len(_JOIN_PREFIX):]
        pieces.append(payload)
        raw = _b64decode(payload, urlsafe=True)
        try:
            data = decode(raw) if raw else None
        except NotJSON:
            data = None
        if isinstance(data, dict) and isinstance(data.get("bearer"), str):
            bearer = data["bearer"]
            pieces.append(bearer)
    if bearer is not None and bearer.startswith(_BEARER_PREFIX):
        # The id is hex and ends at the first ``_``; the secret is base64url and may hold ``_``.
        _, sep, secret = bearer[len(_BEARER_PREFIX):].partition("_")
        if sep and secret:
            pieces += _secret_part(secret)
    pieces = [piece.rstrip("=") for piece in pieces]
    return [piece for piece in pieces if len(piece) >= _REDACT_MIN]


def _base64(form: str) -> set[str]:
    """The base64 of ``form``'s UTF-8, standard and URL-safe, with and without padding, and the
    part of it that depends on ``form`` alone when ``form`` starts 0, 1 or 2 bytes into a longer
    encoded text (a peer that quotes the whole request body in base64). An encoding shorter
    than ``_REDACT_MIN`` characters without its padding is left out: a value of 5 bytes or less
    encodes to a few letters that ordinary words contain, and raw masking covers such a value."""
    raw = form.encode("utf-8", "surrogatepass")
    texts = {base64.b64encode(raw).decode("ascii")}
    for part in (raw, raw[2:], raw[1:]):  # where the value starts 0, 1 or 2 bytes into a group
        texts.add(base64.b64encode(part[: len(part) // 3 * 3]).decode("ascii"))
    texts |= {text.rstrip("=") for text in texts}
    texts |= {text.replace("+", "-").replace("/", "_") for text in texts}
    return {text for text in texts if len(text.rstrip("=")) >= _REDACT_MIN}


def _hex(form: str) -> set[str]:
    """The hex of ``form``'s UTF-8, lower and upper case. Each byte is two digits, so the hex of
    a longer text that holds ``form`` (a peer that quotes the request head in hex) contains it as
    it is. Left out under ``_REDACT_MIN`` digits, as :func:`_base64`."""
    text = form.encode("utf-8", "surrogatepass").hex()
    return {text, text.upper()} if len(text) >= _REDACT_MIN else set()


def _forms(piece: str) -> set[str]:
    """``piece`` raw and JSON-escaped up to ``_ESCAPE_DEPTH`` times, with and without
    ``ensure_ascii`` at each level; the base64 forms (:func:`_base64`) and the hex forms
    (:func:`_hex`) of ``piece`` raw and escaped once (as a request body carries it); and the
    percent-encoding of each of these."""
    levels = [{piece}]
    for _ in range(_ESCAPE_DEPTH):
        levels.append({json.dumps(form, ensure_ascii=ascii_only)[1:-1] for form in levels[-1] for ascii_only in (True, False)})
    forms = {form for level in levels for form in level}
    forms |= {text for form in levels[0] | levels[1] for text in _base64(form) | _hex(form)}
    return forms | {quote(form, safe="") for form in forms}


def mask(text: str, secrets: Iterable[object]) -> str:
    """``text`` with every non-empty string of ``secrets`` and each of its :func:`components`
    replaced by ``***``, raw, JSON-escaped up to ``_ESCAPE_DEPTH`` times (a body a peer quotes
    in its error), in base64 (:func:`_base64`), in hex, lower or upper case (:func:`_hex`, also
    inside the hex of a longer text such as a request head) or percent-encoded; no other
    encoding is covered. Plain text replacement, so any character in a secret is fine. Longer
    forms go first, so a whole value is masked before the pieces inside it. A form that the
    mask text contains is never matched, and the replacement repeats until nothing changes, so
    masking twice changes nothing."""
    if not text:
        return text
    forms: set[str] = set()
    for secret in secrets:
        if not isinstance(secret, str) or not secret:
            continue
        for piece in (secret, *components(secret)):
            forms |= _forms(piece)
    ordered = sorted((form for form in forms if form not in _MASK), key=len, reverse=True)
    while True:
        masked = text
        for form in ordered:
            masked = masked.replace(form, _MASK)
        if masked == text:
            return text
        text = masked


def _tls_context(cadata: str | bytes) -> ssl.SSLContext:
    """A client context that trusts only ``cadata``: TLS 1.2+, chain and host name/IP SAN
    verified, never the system store, no key log, strict X.509 where Python defaults to it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.hostname_checks_common_name = False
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
    - :meth:`redact`: removes the key, other secrets and the components of each from a text.
    """

    __slots__ = ("cluster_id", "token_id", "ca_certificate", "_ctx", "_key")

    cluster_id: str
    token_id: str
    ca_certificate: str
    _ctx: ssl.SSLContext
    _key: _Sealed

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
        if ctx.cert_store_stats().get("x509_ca", 0) < 1:
            raise _malformed("ca_certificate is not a certificate")

        key = object.__new__(cls)
        key.cluster_id = fields["cluster_id"]
        key.token_id = fields["token_id"]
        key.ca_certificate = ca_text
        key._ctx = ctx
        key._key = _Sealed(text)
        return key

    def bearer(self) -> str:
        """The key text, for the ``Authorization`` header only."""
        return self._key.reveal()

    def tls_context(self) -> ssl.SSLContext:
        """The client ``SSLContext`` trusting only the key's CA."""
        return self._ctx

    def redact(self, text: str, others: Iterable[object] = ()) -> str:
        """``text`` with the key, every string of ``others`` and the components of each
        (:func:`mask`) replaced by ``***``."""
        return mask(text, (self._key.reveal(), *others))

    def __repr__(self) -> str:
        return "ApiKey(<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("an API key cannot be pickled")
