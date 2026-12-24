"""``cluster.updates``: the updates of ``nca`` itself (``GET /v3/update``, ``POST
/v3/update:start``). A cluster updates itself once a day; ``cluster.deploy(Updates(...))`` turns
that off or names another source."""

from __future__ import annotations

from ._common import masked
from ._transport import Transport
from .status import UpdateStatus

__all__ = ["UpdateCollection"]


@masked
class UpdateCollection:
    """``cluster.updates``: which version of ``nca`` the machines run and whether they are moving
    to a newer one. Obtained from ``Cluster``. Both calls need an admin key."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"UpdateCollection({self._transport.endpoint!r})"

    def status(self) -> UpdateStatus:
        """The version, a running or stopped update, the last and the next check, and every
        machine."""
        return UpdateStatus._from_wire(self._transport.request("GET", "/v3/update"))

    def start(self) -> UpdateStatus:
        """Asks the source now and starts the update when it offers a newer release; the update
        goes on without this client. Otherwise nothing changes and ``last_check.message`` says
        why. During an update it starts no second one; after one that stopped it tries again."""
        return UpdateStatus._from_wire(self._transport.request("POST", "/v3/update:start", {}, write="repeatable"))
