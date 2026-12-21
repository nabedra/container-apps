"""``cluster.secrets`` (plan: ``cluster/secrets.md``; wire: ``docs/api/v3.md`` §7.6, §11.7)."""

from __future__ import annotations

import builtins

from ._common import check_dns_id, items_of, masked, scrubbed
from ._transport import Transport, seg
from ._units import invalid
from .status import SecretInfo

__all__ = ["SecretCollection"]

_MAX_VALUE_BYTES = 1024 * 1024


def _path(name: str, suffix: str = "") -> str:
    return f"/v3/secrets/{seg(check_dns_id(name, 'name'))}{suffix}"


def _value(value: object) -> str:
    # The messages never contain the value.
    if not isinstance(value, str):
        raise invalid("value", "must be a string")
    size = len(value.encode("utf-8", "surrogatepass"))
    if size == 0:
        raise invalid("value", "must not be empty")
    if size > _MAX_VALUE_BYTES:
        raise invalid("value", "must be at most 1 MiB of UTF-8")
    return value


@masked
class SecretCollection:
    """``cluster.secrets``: write-only secret values, read back as metadata only. Obtained from
    ``Cluster``. Values never appear in a declaration, a deployment diff, an error or a ``repr``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"SecretCollection({self._transport.endpoint!r})"

    def list(self) -> builtins.list[SecretInfo]:
        """Metadata of every secret."""
        items = self._transport.paginate("/v3/secrets")
        return items_of(items, lambda item, path: SecretInfo._from_wire(item, path=path))

    def get(self, name: str) -> SecretInfo:
        """The secret's metadata (never its value). Raises ``NotFoundError`` when absent."""
        return SecretInfo._from_wire(self._transport.request("GET", _path(name)))

    @scrubbed
    def set(self, name: str, value: str) -> SecretInfo:
        """Creates or changes the secret. Setting the same value again is a no-op (same
        version); a new value is a new version and rolls out the apps that reference it. An
        exception it raises holds the value in no text and in no local variable of the SDK's
        frames in its traceback."""
        path = _path(name)
        secret = _value(value)
        data = self._transport.request("PUT", path, {"value": secret}, write="repeatable", redact=[secret])
        return SecretInfo._from_wire(data)

    def remove(self, name: str) -> None:
        """Removes the secret (idempotent for a missing one). Raises ``ConflictError`` while an
        app, job or webhook references it."""
        self._transport.request("DELETE", _path(name), write="repeatable")
