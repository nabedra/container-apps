"""``cluster.prices`` (plan: ``cluster/usage.md``; wire: ``docs/api/v3.md`` §7.5, §11.12)."""

from __future__ import annotations

from ._common import masked, spec_from_wire
from ._transport import Transport
from .specs import PriceSheet

__all__ = ["PriceCollection"]


@masked
class PriceCollection:
    """``cluster.prices``: the cluster's one :class:`PriceSheet`. Obtained from ``Cluster``.
    Costs are computed on read, so changing the sheet re-prices history."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"PriceCollection({self._transport.endpoint!r})"

    def get(self) -> PriceSheet:
        """The deployed price sheet. Raises ``NotFoundError`` when none is deployed."""
        return spec_from_wire(self._transport, PriceSheet, self._transport.request("GET", "/v3/prices"), "PriceSheet")

    def remove(self, *, if_version: int | None = None) -> None:
        """Removes the price sheet (idempotent when none is deployed)."""
        self._transport.request("DELETE", "/v3/prices", write="repeatable", if_match=if_version)
