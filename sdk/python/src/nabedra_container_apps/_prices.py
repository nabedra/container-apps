"""``cluster.prices`` (plan: ``cluster/usage.md``; wire: ``docs/api/v2.md`` §7.5, §11.12)."""

from __future__ import annotations

from ._common import spec_from_wire
from ._deployment import Deployment
from ._transport import Transport
from ._units import invalid
from .specs import PriceSheet

__all__ = ["PriceCollection"]


class PriceCollection:
    """``cluster.prices``: the cluster's one :class:`PriceSheet`. Obtained from ``Cluster``.
    Costs are computed on read, so changing the sheet re-prices history."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"PriceCollection({self._transport.endpoint!r})"

    def get(self) -> PriceSheet:
        """The deployed price sheet. Raises ``NotFoundError`` when none is deployed."""
        return spec_from_wire(PriceSheet, self._transport.request("GET", "/v2/prices"), "PriceSheet")

    def deploy(self, sheet: PriceSheet, *, expected_revision: int | None = None) -> Deployment:
        """Creates or replaces the price sheet (identical state is a no-op)."""
        if not isinstance(sheet, PriceSheet):
            raise invalid("sheet", "must be a PriceSheet")
        data = self._transport.request(
            "PUT", "/v2/prices", sheet.to_dict(), write="repeatable", if_match=expected_revision
        )
        return Deployment._from_wire(data, self._transport)

    def remove(self, *, expected_revision: int | None = None) -> None:
        """Removes the price sheet (idempotent when none is deployed)."""
        self._transport.request("DELETE", "/v2/prices", write="repeatable", if_match=expected_revision)
