"""``cluster.registries`` (plan: ``cluster/registries.md``; wire: ``docs/api/v2.md`` §7.6,
§11.8)."""

from __future__ import annotations

import builtins
import re

from ._common import items_of
from ._transport import Transport, seg
from ._units import invalid
from .status import CheckResult, RegistryInfo

__all__ = ["RegistryCollection"]

_HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?"
)
_MAX_USERNAME = 256
_MAX_PASSWORD = 64 * 1024


def _host(value: object) -> str:
    """A registry host: lowercase ``host[:port]``, no scheme, path or user information."""
    if not isinstance(value, str) or not value:
        raise invalid("host", "must be a registry host such as \"ghcr.io\"")
    host = value.lower()
    if len(host) > 255 or _HOST.fullmatch(host) is None:
        raise invalid("host", "must be a registry host[:port] such as \"ghcr.io\", without a scheme, path or user information")
    return host


def _path(host: str, suffix: str = "") -> str:
    return f"/v2/registries/{seg(_host(host))}{suffix}"


class RegistryCollection:
    """``cluster.registries``: logins for pulling private images, one per registry host.
    Obtained from ``Cluster``. Configuration, not a declaration: it never produces a
    ``Deployment`` and never restarts pods."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"RegistryCollection({self._transport.endpoint!r})"

    def set(self, host: str, *, username: str, password: str) -> RegistryInfo:
        """Creates or changes the login for ``host`` (identical values are a no-op). The password
        is write-only: stored encrypted, never returned, logged or included in an error."""
        path = _path(host)
        if not isinstance(username, str) or not username:
            raise invalid("username", "must be a non-empty string")
        if len(username) > _MAX_USERNAME:
            raise invalid("username", f"must be at most {_MAX_USERNAME} characters")
        if not isinstance(password, str) or not password:
            raise invalid("password", "must be a non-empty string")
        if len(password.encode("utf-8", "surrogatepass")) > _MAX_PASSWORD:
            raise invalid("password", "must be at most 64 KiB")
        data = self._transport.request(
            "PUT", path, {"username": username, "password": password}, write="repeatable", redact=[password]
        )
        return RegistryInfo._from_wire(data)

    def list(self) -> builtins.list[RegistryInfo]:
        """Every registry login (never the passwords)."""
        items = self._transport.paginate("/v2/registries")
        return items_of(items, lambda item, path: RegistryInfo._from_wire(item, path=path))

    def get(self, host: str) -> RegistryInfo:
        """The login for ``host``. Raises ``NotFoundError`` when there is none."""
        return RegistryInfo._from_wire(self._transport.request("GET", _path(host)))

    def remove(self, host: str) -> None:
        """Removes the login (idempotent for a missing host). Running pods keep running; later
        pulls from that host are anonymous."""
        self._transport.request("DELETE", _path(host), write="repeatable")

    def test(self, host: str) -> CheckResult:
        """Authenticates against the registry with the stored login."""
        return CheckResult._from_wire(self._transport.request("POST", _path(host, ":test"), {}))
