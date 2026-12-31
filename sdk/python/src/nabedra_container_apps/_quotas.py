"""``cluster.quotas``: label quotas (``GET /v3/quotas``, ``PUT``, ``GET`` and ``DELETE
/v3/quotas/{key}/{value}``)."""

from __future__ import annotations

import builtins
import re
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ._common import items_of, masked
from ._transport import Transport, seg
from ._units import Size, invalid, parse_size
from .errors import ValidationError
from .specs import _check_int, _check_labels, _check_number, _key
from .status import Quota

__all__ = ["QuotaCollection"]

_SELECTOR = "must be a mapping of exactly one label key to a value or \"*\", such as {\"account\": \"acct_42\"}"
_ZERO_SIZE = re.compile(r"0+(?:\.0+)?(?:Ki|Mi|Gi|Ti|Pi|K|k|M|G|T|P)?")


def _path(selector: object) -> str:
    """``/v3/quotas/{key}/{value}`` of a selector: one label pair whose value may be ``"*"``."""
    if not isinstance(selector, Mapping) or len(selector) != 1:
        raise invalid("selector", _SELECTOR)
    [(key, value)] = _check_labels(selector, "selector").items()
    if not value:
        raise invalid(_key("selector", key), "must not be empty")
    return f"/v3/quotas/{seg(key)}/{seg(value)}"


def _cpu_milli(value: object, path: str = "cpu") -> int:
    """Cores as whole millicores, rounded to the nearest (a half millicore up), as ``nca quota set
    --cpu`` rounds them: from the decimal form of the number, so ``0.5005`` is 501."""
    cores = _check_number(value, path)
    if cores < 0:
        raise invalid(path, "must be at least 0")
    if cores > 1e12:
        raise invalid(path, "is too large")
    return int((Decimal(str(cores)) * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _memory_bytes(value: object, path: str = "memory") -> int:
    """A ``Size`` in bytes; unlike a reservation, a quota of no memory (``0``, ``"0Gi"``) is valid."""
    try:
        return parse_size(value, path=path)
    except ValidationError:
        if (isinstance(value, int) and not isinstance(value, bool) and value == 0) or (
            isinstance(value, str) and _ZERO_SIZE.fullmatch(value)
        ):
            return 0
        raise


@masked
class QuotaCollection:
    """``cluster.quotas``: bounds on what the apps, jobs and sandboxes with a label pair hold.
    ``cpu`` and ``memory`` count apps and jobs at ``max_cpu`` and ``max_memory`` and running
    sandboxes at their full size. A pod without that maximum doesn't start there.
    ``reserved_cpu`` and ``reserved_memory`` count what they reserve, each pod with at least
    0.05 CPU and 64 MiB.

    A selector is one label pair such as ``{"account": "acct_42"}``; the value ``"*"`` is the
    quota of every value of the key that has none of its own. The scheduler places no pod that
    would take the group over a limit: the pod stays pending and its reason names the quota.
    Lowering a quota stops nothing, and workloads without the key are not limited.
    """

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"QuotaCollection({self._transport.endpoint!r})"

    def set(
        self,
        selector: Mapping[str, str],
        *,
        cpu: float | None = None,
        memory: Size | None = None,
        pods: int | None = None,
        reserved_cpu: float | None = None,
        reserved_memory: Size | None = None,
    ) -> Quota:
        """Sets the quota of the pair, replacing it whole: a limit left ``None`` is unlimited.
        ``cpu`` and ``reserved_cpu`` are in cores (rounded to the nearest whole millicore), ``memory``
        and ``reserved_memory`` are a ``Size``. ``pods=0`` lets nothing new start."""
        path = _path(selector)
        body: dict[str, Any] = {
            "cpu_milli": None if cpu is None else _cpu_milli(cpu),
            "memory_bytes": None if memory is None else _memory_bytes(memory),
            "pods": None if pods is None else _check_int(pods, "pods", minimum=0),
        }
        # A cluster before 1.3.1 refuses names it does not know.
        if reserved_cpu is not None:
            body["reserved_cpu_milli"] = _cpu_milli(reserved_cpu, "reserved_cpu")
        if reserved_memory is not None:
            body["reserved_memory_bytes"] = _memory_bytes(reserved_memory, "reserved_memory")
        return Quota._from_wire(self._transport.request("PUT", path, body, write="repeatable"))

    def get(self, selector: Mapping[str, str]) -> Quota:
        """The limits in force for the pair (its own quota, else the ``*`` quota of the key, else
        none: ``explicit`` says which) and what its group holds now. Never ``NotFoundError``."""
        return Quota._from_wire(self._transport.request("GET", _path(selector)))

    def list(self) -> builtins.list[Quota]:
        """Every quota set, with what each group holds (zeros for a ``*`` quota)."""
        items = self._transport.paginate("/v3/quotas")
        return items_of(items, lambda item, path: Quota._from_wire(item, path=path))

    def remove(self, selector: Mapping[str, str]) -> None:
        """Removes the pair's own quota (idempotent for a missing one)."""
        self._transport.request("DELETE", _path(selector), write="repeatable")
