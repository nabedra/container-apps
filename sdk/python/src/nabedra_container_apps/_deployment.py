"""``Deployment``: the receipt of a deploy, rollback or restart (plan: ``cluster/deployments.md``;
wire: ``docs/api/v3.md`` §10)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, cast

from . import errors
from ._common import timeout_seconds, wait_until
from ._transport import Transport, seg
from ._units import JSON, Timeout
from .status import Change, DeploymentAction, DeploymentStatus, _Wire

__all__ = ["Deployment", "Preview"]


@dataclass(frozen=True)
class Preview:
    """Reviewed changes. The exact original request is kept apart from the display data."""

    changes: tuple[Change, ...]
    resolved_images: dict[str, dict[str, str]]
    review_token: str = field(repr=False)
    _request: str = field(repr=False)

    @classmethod
    def _from_wire(cls, data: Any, request: JSON) -> Preview:
        wire = _Wire(data, "", "Preview")
        changes = tuple(Change._from_wire(item, path=f"changes[{i}]") for i, item in enumerate(wire.items("changes")))
        resolved = wire.obj("resolved_images")
        images = _Wire(resolved, "resolved_images", "Preview")
        pins = {key: images.text_map(key) for key in resolved}
        return cls(changes, pins, wire.text("review_token"), json.dumps(request, allow_nan=False))

    def _commit(self) -> JSON:
        data: JSON = json.loads(self._request)
        data.update(dry_run=False, review_token=self.review_token)
        return data


# admin API v3: ``wait_ready`` polls ``GET /v3/deployments/{id}`` every second.
_POLL_SECONDS = 1.0


@dataclass(frozen=True)
class Deployment:
    """Receipt for a committed deployment, or a no-op against the existing desired state.

    Each receipt identifies the committed generations it follows.
    ``revision``: the cluster revision after the commit (unchanged on a no-op).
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
        data = self._transport.request("GET", f"/v3/deployments/{seg(self.id)}", budget=budget)
        return DeploymentStatus._from_wire(data)

    def wait_ready(self, *, timeout: Timeout | None = "5m") -> DeploymentStatus:
        """Waits until the committed generation is ready and returns its status.

        Polls the deployment ID, including unchanged targets still rolling.
        DeploymentError carries the terminal state and targets. A caller timeout
        leaves the rollout running.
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
            if state in ("failed", "superseded", "stopped"):
                raise errors.DeploymentError(
                    f"deployment {self.id} {state}{detail}", state, self.id, tuple(status.apps),
                )
            return None

        def expired() -> errors.ContainerAppsError:
            targets = tuple(seen[0].apps) if seen else ()
            detail = f": {seen[0].message}" if seen and seen[0].message else ""
            last = f"its last state is {seen[0].state}{detail}" if seen else "its state could not be read"
            return errors.DeploymentError(
                f"deployment {self.id} was not ready within {timeout}; {last}", "timeout", self.id, targets,
            )

        return wait_until(self._transport, poll, interval=_POLL_SECONDS, deadline=deadline, expired=expired)
