"""``cluster.usage``: the cluster's one :class:`UsageWebhook` (``GET`` and ``DELETE
/v3/usage-webhook``, ``POST /v3/usage-webhook:test``). It is declared with
``cluster.deploy(UsageWebhook(...))``; its deliveries are read with ``webhook.verify_usage``."""

from __future__ import annotations

from ._common import masked
from ._transport import Transport
from .status import CheckResult, UsageStatus

__all__ = ["UsageCollection"]


@masked
class UsageCollection:
    """``cluster.usage``: the deployed usage webhook and its delivery backlog. Obtained from
    ``Cluster``. The cluster keeps no usage history: what the receiver acknowledged is gone."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"UsageCollection({self._transport.endpoint!r})"

    def get(self) -> UsageStatus:
        """The declaration, the number of undelivered batches, when the oldest was sealed and the
        last error. Raises ``NotFoundError`` when no ``UsageWebhook`` is deployed."""
        return UsageStatus._from_wire(self._transport.request("GET", "/v3/usage-webhook"))

    def test(self) -> CheckResult:
        """Sends one signed batch with no records to the webhook's URL; ``ok`` when it answered
        2xx."""
        return CheckResult._from_wire(self._transport.request("POST", "/v3/usage-webhook:test", {}))

    def remove(self, *, if_version: int | None = None) -> None:
        """Removes the ``UsageWebhook`` and discards its undelivered batches (idempotent when
        none is deployed)."""
        self._transport.request("DELETE", "/v3/usage-webhook", write="repeatable", if_match=if_version)
