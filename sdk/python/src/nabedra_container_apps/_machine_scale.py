"""``cluster.machine_scale``: the cluster's one :class:`MachineScale` (``GET`` and ``DELETE
/v3/machine-scale``). It is declared with ``cluster.deploy(MachineScale(...))``."""

from __future__ import annotations

from ._common import masked
from ._transport import Transport
from .status import MachineScaleStatus

__all__ = ["MachineScaleCollection"]


@masked
class MachineScaleCollection:
    """``cluster.machine_scale``: the deployed worker bounds and the current worker count.
    Obtained from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"MachineScaleCollection({self._transport.endpoint!r})"

    def get(self) -> MachineScaleStatus:
        """Worker bounds, counts, launch problems and any zone coverage information.
        Raises ``NotFoundError`` when no ``MachineScale`` is deployed."""
        return MachineScaleStatus._from_wire(self._transport.request("GET", "/v3/machine-scale"))

    def remove(self, *, if_version: int | None = None) -> None:
        """Removes the ``MachineScale`` (idempotent when none is deployed). Refused with
        ``ConflictError`` while a responder for ``capacity.needed`` exists."""
        self._transport.request("DELETE", "/v3/machine-scale", write="repeatable", if_match=if_version)
