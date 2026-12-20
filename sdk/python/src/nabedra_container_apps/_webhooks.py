"""``cluster.webhooks`` (plan: ``cluster/webhooks.md``; wire: ``docs/api/v3.md`` §7.4, §11.11)."""

from __future__ import annotations

import builtins

from ._common import check_dns_id, check_limit, items_of, masked, spec_from_wire
from ._transport import Transport, seg
from .specs import Webhook
from .status import CheckResult, Delivery

__all__ = ["WebhookCollection"]


def _path(id: str, suffix: str = "") -> str:
    return f"/v3/webhooks/{seg(check_dns_id(id, 'id'))}{suffix}"


@masked
class WebhookCollection:
    """``cluster.webhooks``: push delivery of committed events to HTTPS URLs. Obtained from
    ``Cluster``. A cluster that does not ship webhooks answers ``UnavailableError``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"WebhookCollection({self._transport.endpoint!r})"

    def list(self) -> builtins.list[Webhook]:
        """Every webhook, as its stored declaration."""
        items = self._transport.paginate("/v3/webhooks")
        return items_of(items, lambda item, path: spec_from_wire(self._transport, Webhook, item, f"Webhook ({path})"))

    def get(self, id: str) -> Webhook:
        """The webhook's stored declaration. Raises ``NotFoundError`` when absent."""
        return spec_from_wire(self._transport, Webhook, self._transport.request("GET", _path(id)), "Webhook")

    def remove(self, id: str, *, if_version: int | None = None) -> None:
        """Removes the webhook (idempotent for a missing one)."""
        self._transport.request("DELETE", _path(id), write="repeatable", if_match=if_version)

    def test(self, id: str) -> CheckResult:
        """Sends one signed ``webhook.test`` event to this webhook's URL; ``ok`` when it answered
        2xx."""
        return CheckResult._from_wire(self._transport.request("POST", _path(id, ":test"), {}))

    def deliveries(self, id: str, *, limit: int | None = None) -> builtins.list[Delivery]:
        """The webhook's deliveries, newest first (at most ``limit``)."""
        items = self._transport.paginate(_path(id, "/deliveries"), limit=check_limit(limit))
        return items_of(items, lambda item, path: Delivery._from_wire(item, path=path))
