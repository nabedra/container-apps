"""``cluster.links``: the websites this cluster is linked to (``GET /v3/links``, ``DELETE
/v3/links/{id}``). ``nca setup TOKEN`` on a controller adds one."""

from __future__ import annotations

import builtins

from ._common import check_opaque_id, items_of, masked
from ._transport import Transport, seg
from .status import Link

__all__ = ["LinkCollection"]


@masked
class LinkCollection:
    """``cluster.links``: the websites that may use this cluster's API, each within the scope its
    token was made with. Obtained from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"LinkCollection({self._transport.endpoint!r})"

    def list(self) -> builtins.list[Link]:
        """Every link: its website, what it may do and whether it works."""
        items = self._transport.paginate("/v3/links")
        return items_of(items, lambda item, path: Link._from_wire(item, path=path))

    def remove(self, id: str) -> None:
        """Ends the website's access (idempotent for an unknown ID). It needs nothing from the
        website, so it works while that is down. Apps, jobs and machines stay as they are. Worker
        invites the website made before stay valid until they are used or expire. Needs an admin
        key."""
        self._transport.request("DELETE", f"/v3/links/{seg(check_opaque_id(id, 'id'))}", write="repeatable")
