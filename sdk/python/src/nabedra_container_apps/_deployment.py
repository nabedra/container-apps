"""``Deployment``: the receipt of a deploy, rollback or restart (plan: ``cluster/deployments.md``;
wire: ``docs/api/v2.md`` §10)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, cast

from . import errors
from ._common import timeout_seconds, wait_until
from ._transport import Transport, seg
from ._units import Timeout
from .status import Change, DeploymentAction, DeploymentStatus, _Wire

__all__ = ["Deployment"]

# v2.md §10.2: ``wait_ready`` polls ``GET /v2/deployments/{id}`` every second.
_POLL_SECONDS = 1.0


@dataclass(frozen=True)
class Deployment:
    """Receipt for a committed deployment, or a no-op against the existing desired state.

    ``id``: the stable reference of the operation and its target generation. ``kind``:
    ``"app"``, ``"batch"``, ``"connection"``, ``"cron"``, ``"webhook"`` or ``"prices"``.
    ``resource_id``: the app ID, the sorted app IDs joined by ``","`` for a batch, the connection
    ID, cron ID, webhook name or ``"prices"``. ``app_id``: the app ID of an app deployment, else
    ``None``. ``revision``: the cluster revision after the commit (unchanged on a no-op).
    ``action``: ``"created"``, ``"updated"``, ``"unchanged"`` or ``"restarted"``. ``changes``: one
    :class:`Change` per changed resource (empty for a no-op and a restart).

    The receipt keeps a reference to the client only for :meth:`status` and :meth:`wait_ready`.
    Closing the client never interrupts the rollout in the cluster.
    """

    id: str
    kind: str
    resource_id: str
    app_id: str | None
    revision: int
    action: DeploymentAction
    changes: list[Change]
    _transport: Transport = field(repr=False, compare=False)

    @classmethod
    def _from_wire(cls, data: Any, transport: Transport) -> Deployment:
        wire = _Wire(data, "", "Deployment")
        changes_path = wire.at("changes")
        return cls(
            id=wire.text("id"),
            kind=wire.text("kind"),
            resource_id=wire.text("resource_id"),
            app_id=wire.opt_text("app_id"),
            revision=wire.integer("revision"),
            action=cast(DeploymentAction, wire.text("action")),
            changes=[
                Change._from_wire(item, path=f"{changes_path}[{index}]")
                for index, item in enumerate(wire.items("changes"))
            ],
            _transport=transport,
        )

    def status(self) -> DeploymentStatus:
        """The rollout progress of this deployment's target generation (one request).

        Raises ``NotFoundError`` once the deployment record has expired (7 days).
        """
        return self._status(None)

    def _status(self, budget: float | None) -> DeploymentStatus:
        data = self._transport.request("GET", f"/v2/deployments/{seg(self.id)}", budget=budget)
        return DeploymentStatus._from_wire(data)

    def wait_ready(self, *, timeout: Timeout | None = "5m") -> DeploymentStatus:
        """Waits until the committed generation is ready and returns its status.

        Polls :meth:`status` once a second. Returns only for ``ready``: every desired pod runs the
        target generation and is ready (or, for a connection, cron, webhook or price sheet, the
        declaration is committed). An ``unchanged`` deployment that points at a rollout still in
        progress waits for that rollout. Raises :class:`DeploymentFailedError` (``failed``),
        :class:`SupersededError` (a newer generation replaced the target, or the app was removed),
        :class:`DeploymentStoppedError` (the app is stopped) or :class:`TimeoutError` when
        ``timeout`` (a ``Duration`` or numeric seconds; ``None``: no deadline) passes first.

        Only the deployment's own ``state`` decides, never the ``state`` of its app entries: an
        app that reads ``"degraded"`` after its generation rolled out does not turn a ``ready``
        deployment back, so the wait returns. Any other state (``pending``, ``rolling_out``, or one
        this SDK does not know) keeps the wait polling until one of the above or the deadline.

        Before the deadline it raises only for an answer waiting cannot change: the three states
        above, ``NotFoundError`` (unknown or expired deployment), ``AuthenticationError`` or
        ``ForbiddenError``, any other error answer or a malformed one, and ``TransportError`` for a
        closed client. A poll that fails only because its retries ran out (no answer, ``503``,
        ``504``) is absorbed and polling goes on with back-off; the ``TimeoutError`` at the
        deadline then carries the last such error as its ``__cause__``.
        """
        seconds = timeout_seconds(timeout)
        deadline = None if seconds is None else time.monotonic() + seconds
        seen: list[DeploymentStatus] = []

        def poll(budget: float | None) -> DeploymentStatus | None:
            status = self._status(budget)
            seen[:] = [status]
            state = status.state
            detail = f": {status.message}" if status.message else ""
            if state == "ready":
                return status
            if state == "failed":
                raise errors.DeploymentFailedError(f"deployment {self.id} ({self.resource_id}) failed{detail}")
            if state == "superseded":
                raise errors.SupersededError(
                    f"deployment {self.id} ({self.resource_id}) was superseded before it became ready{detail}"
                )
            if state == "stopped":
                raise errors.DeploymentStoppedError(
                    f"deployment {self.id} ({self.resource_id}) cannot become ready: the app is stopped{detail}"
                )
            return None

        def expired() -> errors.ContainerAppsError:
            if not seen:
                return errors.TimeoutError(
                    f"deployment {self.id} ({self.resource_id}): no poll got an answer within {timeout}"
                )
            status = seen[0]
            detail = f": {status.message}" if status.message else ""
            return errors.TimeoutError(
                f"deployment {self.id} ({self.resource_id}) is still {status.state} after {timeout}{detail}"
            )

        return wait_until(self._transport, poll, interval=_POLL_SECONDS, deadline=deadline, expired=expired)
