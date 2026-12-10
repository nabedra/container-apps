"""``cluster.machines`` (plan: ``cluster/machines.md``; wire: ``docs/api/v2.md`` §11.4)."""

from __future__ import annotations

import builtins
import time
from collections.abc import Mapping
from typing import Any, Literal, get_args

from . import errors
from ._common import (
    check_flag,
    check_opaque_id,
    duration_ms,
    items_of,
    label_query,
    malformed,
    object_of,
    pause,
    timeout_seconds,
)
from ._tokens import issue
from ._transport import QueryValue, Transport, seg
from ._units import Duration, Timeout, invalid
from .specs import _check_labels
from .status import ClusterResources, Machine, MachineState, Metrics, Pod, Token

__all__ = ["MachineCollection"]

# v2.md §11.4: the SDK polls the drain state every 2 s.
_DRAIN_POLL_SECONDS = 2.0
# How long past the server's drain deadline the SDK keeps polling for the server to report
# the (reverted) timeout before giving up on its own.
_DRAIN_GRACE_SECONDS = 60.0


def _path(machine_id: str, suffix: str = "") -> str:
    return f"/v2/machines/{seg(check_opaque_id(machine_id, 'machine_id'))}{suffix}"


class MachineCollection:
    """``cluster.machines``: enrolled hosts, invites, labels, drain and removal. Obtained from
    ``Cluster``. Machines are never declared; a host joins with an invite token."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"MachineCollection({self._transport.endpoint!r})"

    def list(
        self,
        *,
        labels: Mapping[str, str] | None = None,
        status: MachineState | None = None,
    ) -> builtins.list[Machine]:
        """Every enrolled machine; ``labels`` and ``status`` filter the list."""
        query: builtins.list[tuple[str, QueryValue]] = list(label_query(labels))
        if status is not None:
            if status not in get_args(MachineState):
                raise invalid("status", "must be one of " + ", ".join(get_args(MachineState)))
            query.append(("status", status))
        items = self._transport.paginate("/v2/machines", query=query)
        return items_of(items, lambda item, path: Machine._from_wire(item, path=path))

    def get(self, machine_id: str) -> Machine:
        """The machine. Raises ``NotFoundError`` when it is not enrolled."""
        return Machine._from_wire(self._transport.request("GET", _path(machine_id)))

    def status(self, machine_id: str) -> Machine:
        """The machine's current observed state (the same snapshot as :meth:`get`)."""
        return Machine._from_wire(self._transport.request("GET", _path(machine_id)))

    def resources(self, machine_id: str) -> ClusterResources:
        """The machine's capacity, allocatable, allocated and available resources."""
        return ClusterResources._from_wire(self._transport.request("GET", _path(machine_id, "/resources")))

    def metrics(self, machine_id: str) -> Metrics:
        """Observed usage on the machine."""
        return Metrics._from_wire(self._transport.request("GET", _path(machine_id, "/metrics")))

    def pods(self, machine_id: str) -> builtins.list[Pod]:
        """The pods placed on the machine, handler-run pods included."""
        items = self._transport.paginate(_path(machine_id, "/pods"))
        return items_of(items, lambda item, path: Pod._from_wire(item, path=path))

    def invite(
        self,
        *,
        role: Literal["worker", "controller"] = "worker",
        labels: Mapping[str, str] | None = None,
        expires_in: Duration = "15m",
        max_uses: int = 1,
    ) -> Token:
        """Issues a join token; it never provisions a host.

        ``role="worker"`` issues a ``join-as-worker`` token, ``"controller"`` a
        ``join-as-controller`` token (highly privileged; never for autoscaled hosts). ``labels``
        (workers only) are applied to every host that joins with it. The returned
        ``Token.bootstrap`` is a shell script that installs ``nca`` and joins, meant for
        cloud-init user-data. The token becomes usable only after the SDK has received its value
        and confirmed it; calling again after a ``TransportError`` is safe.
        """
        if role not in ("worker", "controller"):
            raise invalid("role", 'must be "worker" or "controller"')
        label_map = _check_labels(labels, "labels")
        if label_map and role != "worker":
            raise invalid("labels", "only worker invites carry labels")
        if not isinstance(max_uses, int) or isinstance(max_uses, bool) or max_uses < 1:
            raise invalid("max_uses", "must be a positive integer")
        body: dict[str, Any] = {
            "role": role,
            "labels": label_map,
            "expires_in": duration_ms(expires_in, "expires_in"),
            "max_uses": max_uses,
        }
        return issue(self._transport, "/v2/machines:invite", body)

    def label(self, machine_id: str, labels: Mapping[str, str | None]) -> None:
        """Sets the machine's labels; a ``None`` value deletes that label. Labels are for
        filtering and price matching and never affect scheduling."""
        if not isinstance(labels, Mapping):
            raise invalid("labels", "must be a mapping of label keys to values or None")
        changes: dict[str, str | None] = {}
        to_set = _check_labels({key: value for key, value in labels.items() if value is not None}, "labels")
        for key, value in labels.items():
            if value is None:
                _check_labels({key: ""}, "labels")
                changes[key] = None
            else:
                changes[key] = to_set[key]
        self._transport.request("POST", _path(machine_id, ":label"), {"labels": changes}, write="repeatable")

    def drain(self, machine_id: str, *, timeout: Timeout | None = "10m") -> None:
        """Stops new placements on the machine, evacuates its pods safely and waits.

        A drain either completes or is undone: when evacuation is unsafe it raises
        ``ConflictError``, when ``timeout`` (``None``: no deadline) passes it raises
        ``TimeoutError``, and in both cases the cluster puts the machine back to ``active``.
        Refused (``ConflictError``) for a machine holding local persistent volumes. A completed
        drain leaves the machine ``draining`` until it is removed.
        """
        seconds = timeout_seconds(timeout)
        timeout_ms = None if seconds is None else max(1, round(seconds * 1000))
        started = time.monotonic()
        start = object_of(
            self._transport.request("POST", _path(machine_id, ":drain"), {"timeout": timeout_ms}, write="repeatable"),
            "drain answer",
        )
        while True:
            state = start.get("state")
            if not isinstance(state, str) or not state:
                # Without a state the drain can never be seen to end: a malformed answer, not a
                # reason to keep polling (forever, with timeout=None).
                raise malformed("drain state", "state is missing or not a string", "state")
            message = start.get("message")
            detail = message if isinstance(message, str) and message else None
            if state == "completed":
                return
            if state == "failed":
                text = detail or "the drain failed"
                if "timed out" in text.lower() or "timeout" in text.lower():
                    raise errors.TimeoutError(f"draining machine {machine_id} timed out: {text}; it is active again")
                raise errors.ConflictError(f"draining machine {machine_id} failed: {text}; it is active again")
            if state == "none":
                raise errors.ConflictError(f"machine {machine_id} has no drain in progress")
            if seconds is not None and time.monotonic() - started > seconds + _DRAIN_GRACE_SECONDS:
                raise errors.TimeoutError(
                    f"draining machine {machine_id} is still {state} {_DRAIN_GRACE_SECONDS:g} s after its "
                    "deadline; check machines.get() before acting on it"
                )
            pause(self._transport, _DRAIN_POLL_SECONDS)
            start = object_of(self._transport.request("GET", _path(machine_id, "/drain")), "drain state")

    def remove(self, machine_id: str, *, force: bool = False) -> None:
        """Forgets the machine (idempotent for a missing one). It does not terminate a VM.
        Without ``force`` the machine must be drained and empty, or unreachable; ``force=True``
        fences an unreachable machine and is for explicit recovery, not scale-in."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if check_flag(force, "force"):
            query.append(("force", True))
        self._transport.request("DELETE", _path(machine_id), query=query, write="repeatable")
