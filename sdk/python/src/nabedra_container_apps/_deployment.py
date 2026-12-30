"""``Deployment``: the receipt of a deploy, redeploy, rollback or restart (plan: ``cluster/deployments.md``;
wire: ``docs/api/v3.md``)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, cast

from . import errors
from ._common import check_share, timeout_seconds, wait_until
from ._transport import Transport, seg
from ._units import JSON, Timeout
from .status import AppStatus, Change, DeploymentAction, DeploymentStatus, _Wire

__all__ = ["Deployment", "Preview"]

# How long a share has to go well before ``wait_ready`` counts it as reached: in this time one
# exit of a new container fails the rollout.
_SHARE_HOLDS_SECONDS = 10.0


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

    def wait_ready(self, *, timeout: Timeout | None = "5m", share: int | None = None) -> DeploymentStatus:
        """Waits until the committed generation is ready and returns its status.

        For an app that goes through the steps of a ``Rollout`` it waits until the first step is
        in effect and has gone well for 10 seconds, and the cluster runs the other steps by
        itself. ``share=50`` waits until at least 50 percent of the visitors have the new version
        in the same way, and ``share=100`` until everybody has it. Give those a ``timeout`` that is
        longer than the steps. An app without steps has no shares, so it only has to be ready.

        A new version of an app with a route is ready once it has answered a request well, or has
        got none for 10 seconds. If every request breaks and few come, it can take 10 minutes to
        fail.

        Polls the deployment ID every half second, including unchanged targets still rolling.
        DeploymentError carries the terminal state and targets. A caller timeout
        leaves the rollout running.
        """
        seconds = timeout_seconds(timeout)
        wanted = 0 if share is None else check_share(share, "share")
        deadline = None if seconds is None else time.monotonic() + seconds
        seen: list[DeploymentStatus] = []
        since: dict[str, float] = {}  # when each app was first seen with the wanted share

        def reached(app: AppStatus) -> bool:
            rollout = app.rollout
            if rollout is None or rollout.state == "kept":
                return app.state in ("ready", "degraded")
            # The cluster says itself when a version that everybody has is through.
            if rollout.state == "starting" or rollout.share == 100 or rollout.share < wanted:
                since.pop(app.id, None)
                return False
            now = time.monotonic()
            return now - since.setdefault(app.id, now) >= _SHARE_HOLDS_SECONDS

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
            if any(app.rollout for app in status.apps) and all([reached(app) for app in status.apps]):
                return status
            return None

        def expired() -> errors.ContainerAppsError:
            targets = tuple(seen[0].apps) if seen else ()
            detail = f": {seen[0].message}" if seen and seen[0].message else ""
            last = f"its last state is {seen[0].state}{detail}" if seen else "its state could not be read"
            goal = "was not ready" if share is None else f"did not reach {share}% of the visitors"
            return errors.DeploymentError(
                f"deployment {self.id} {goal} within {timeout}; {last}", "timeout", self.id, targets,
            )

        return wait_until(self._transport, poll, deadline=deadline, expired=expired)
