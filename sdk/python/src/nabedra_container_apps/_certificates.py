"""``cluster.certificates`` (plan: ``plans/1.2.1/README.md``; wire: ``docs/api/v3.md``,
certificates)."""

from __future__ import annotations

import base64
import builtins
import os
import re

from ._common import check_flag, items_of, masked, scrubbed
from ._transport import Transport, seg
from ._units import invalid
from .status import Certificate

__all__ = ["CertificateCollection"]

_ID = re.compile(r"[0-9a-f]{12}")
_MAX_FILES = 8
_MAX_FILE_BYTES = 64 * 1024


def _id(value: object) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise invalid("id", "must be a certificate ID: 12 lowercase hex characters")
    return value


def _path(id: str) -> str:
    return f"/v3/certificates/{seg(_id(id))}"


def _file(value: object, index: int) -> bytes:
    """One file argument: a path (``str`` or ``os.PathLike``) or the file's contents (``bytes``)."""
    path = f"files[{index}]"
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
    elif isinstance(value, (str, os.PathLike)):
        name = os.fspath(value)
        if not isinstance(name, str) or not name:
            raise invalid(path, "must be a file path or the file's contents as bytes")
        try:
            with open(name, "rb") as handle:
                data = handle.read(_MAX_FILE_BYTES + 1)
        except OSError as error:
            raise invalid(path, f"cannot read {name!r}: {error.strerror or error}") from None
    else:
        raise invalid(path, "must be a file path (str or os.PathLike) or the file's contents as bytes")
    if not data:
        raise invalid(path, "must not be empty")
    if len(data) > _MAX_FILE_BYTES:
        raise invalid(path, "must be at most 64 KiB")
    return data


@masked
class CertificateCollection:
    """``cluster.certificates``: certificates the user already holds, served on every route whose
    domain they cover, and those the cluster gets by itself for the other HTTPS routes. Obtained from ``Cluster``. The private key is write-only: no read, event,
    log line or error returns it."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"CertificateCollection({self._transport.endpoint!r})"

    @scrubbed
    def add(self, *files: str | os.PathLike[str] | bytes, password: str | None = None) -> Certificate:
        """Checks, stores and starts serving a certificate. Pass every file you were given
        (certificate, chain, key, or one PEM or PFX bundle), in any order; the cluster tells
        them apart by content. ``password`` opens an encrypted key or PFX bundle. A certificate
        for exactly the same names replaces the stored one; identical files change nothing."""
        if not 1 <= len(files) <= _MAX_FILES:
            raise invalid("files", f"must be 1 to {_MAX_FILES} files")
        if password is not None and (not isinstance(password, str) or not password):
            raise invalid("password", "must be a non-empty string or None")
        encoded = [base64.b64encode(_file(value, index)).decode("ascii") for index, value in enumerate(files)]
        body: dict[str, object] = {"files": encoded}
        if password is not None:
            body["password"] = password
        data = self._transport.request(
            "POST", "/v3/certificates", body, write="repeatable", redact=[password] if password else []
        )
        return Certificate._from_wire(data)

    def list(self) -> builtins.list[Certificate]:
        """Every certificate: the added ones, those the cluster gets by itself, and one without an
        ``id`` for each domain that has none yet; its ``reason`` says why."""
        pending: builtins.list[object] = []
        items = self._transport.paginate("/v3/certificates", extra={"pending": pending})
        found = items_of(items, lambda item, path: Certificate._from_wire(item, path=path))
        return found + [
            Certificate._pending_from_wire(item, path=f"pending[{index}]") for index, item in enumerate(pending)
        ]

    def get(self, id: str) -> Certificate:
        """One certificate. Raises ``NotFoundError`` when it is not stored."""
        return Certificate._from_wire(self._transport.request("GET", _path(id)))

    def remove(self, id: str, *, force: bool = False) -> None:
        """Deletes the certificate (idempotent for an unknown ID). Raises ``ConflictError`` when it
        is the only stored certificate covering a route's domain, unless ``force`` is true, and
        always for one the cluster got by itself: that one goes with its route."""
        query = {"force": "true"} if check_flag(force, "force") else None
        self._transport.request("DELETE", _path(id), query=query, write="repeatable")
