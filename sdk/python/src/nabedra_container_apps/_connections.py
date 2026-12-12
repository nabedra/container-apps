"""``cluster.connections`` (plan: ``cluster/connections.md``; wire: ``docs/api/v2.md`` §7.2,
§11.9)."""

from __future__ import annotations

import builtins

from ._common import check_dns_id, check_text, items_of, spec_from_wire
from ._deployment import Deployment
from ._transport import QueryValue, Transport, seg
from ._units import invalid
from .specs import Connection

__all__ = ["ConnectionCollection"]


def _path(connection_id: str) -> str:
    return f"/v2/connections/{seg(check_text(connection_id, 'connection_id', max_length=255))}"


class ConnectionCollection:
    """``cluster.connections``: which app may reach which. Obtained from ``Cluster``. Cross-app
    traffic is denied unless a connection allows it."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"ConnectionCollection({self._transport.endpoint!r})"

    def list(self, *, app_id: str | None = None) -> builtins.list[Connection]:
        """Every connection, or those whose source or target is ``app_id``."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if app_id is not None:
            query.append(("app_id", check_dns_id(app_id, "app_id")))
        items = self._transport.paginate("/v2/connections", query=query)
        return items_of(items, lambda item, path: spec_from_wire(Connection, item, f"Connection ({path})"))

    def get(self, connection_id: str) -> Connection:
        """The connection by ID (its ``name``, or ``"<source>-><target>/<protocol>"``). Raises
        ``NotFoundError`` when absent."""
        return spec_from_wire(Connection, self._transport.request("GET", _path(connection_id)), "Connection")

    def deploy(self, connection: Connection, *, expected_revision: int | None = None) -> Deployment:
        """Creates or updates the connection (identical state is a no-op). Both apps must exist."""
        if not isinstance(connection, Connection):
            raise invalid("connection", "must be a Connection")
        data = self._transport.request(
            "PUT", _path(connection.id), connection.to_dict(), write="repeatable", if_match=expected_revision
        )
        return Deployment._from_wire(data, self._transport)

    def remove(self, connection_id: str, *, expected_revision: int | None = None) -> None:
        """Removes the connection (idempotent for a missing one); both apps keep running."""
        self._transport.request("DELETE", _path(connection_id), write="repeatable", if_match=expected_revision)
