"""``cluster.webhooks`` (plan: ``cluster/webhooks.md``; wire: ``docs/api/v2.md`` §7.4, §11.11)."""

from __future__ import annotations

import builtins

from ._common import check_dns_id, check_limit, items_of, spec_from_wire
from ._deployment import Deployment
from ._transport import Transport, seg
from ._units import invalid
from .specs import Webhook
from .status import CheckResult, Delivery

__all__ = ["WebhookCollection"]


def _path(name: str, suffix: str = "") -> str:
    return f"/v2/webhooks/{seg(check_dns_id(name, 'name'))}{suffix}"


class WebhookCollection:
    """``cluster.webhooks``: push delivery of committed events to HTTPS URLs. Obtained from
    ``Cluster``. A cluster that does not ship webhooks answers ``UnavailableError``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"WebhookCollection({self._transport.endpoint!r})"

    def list(self) -> builtins.list[Webhook]:
        """Every webhook, as its stored declaration."""
        items = self._transport.paginate("/v2/webhooks")
        return items_of(items, lambda item, path: spec_from_wire(Webhook, item, f"Webhook ({path})"))

    def get(self, name: str) -> Webhook:
        """The webhook's stored declaration. Raises ``NotFoundError`` when absent."""
        return spec_from_wire(Webhook, self._transport.request("GET", _path(name)), "Webhook")

    def deploy(self, webhook: Webhook, *, expected_revision: int | None = None) -> Deployment:
        """Creates or updates the webhook (identical state is a no-op). A new webhook receives the
        events committed after it."""
        if not isinstance(webhook, Webhook):
            raise invalid("webhook", "must be a Webhook")
        data = self._transport.request(
            "PUT", _path(webhook.name), webhook.to_dict(), write="repeatable", if_match=expected_revision
        )
        return Deployment._from_wire(data, self._transport)

    def remove(self, name: str, *, expected_revision: int | None = None) -> None:
        """Removes the webhook (idempotent for a missing one)."""
        self._transport.request("DELETE", _path(name), write="repeatable", if_match=expected_revision)

    def test(self, name: str) -> CheckResult:
        """Sends one signed ``webhook.test`` event to this webhook's URL; ``ok`` when it answered
        2xx."""
        return CheckResult._from_wire(self._transport.request("POST", _path(name, ":test"), {}))

    def deliveries(self, name: str, *, limit: int | None = None) -> builtins.list[Delivery]:
        """The webhook's deliveries, newest first (at most ``limit``)."""
        items = self._transport.paginate(_path(name, "/deliveries"), limit=check_limit(limit))
        return items_of(items, lambda item, path: Delivery._from_wire(item, path=path))
