"""``cluster.machines`` (plan: ``cluster/machines.md``; wire: ``docs/api/v3.md``)."""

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
    masked,
    object_of,
    scrubbed,
    wait_until,
)
from ._tokens import issue
from ._transport import QueryValue, Transport, seg
from ._units import Duration, Timeout, invalid
from .specs import _check_labels
from .status import Machine, MachineState, Metrics, Pod, Token

__all__ = ["MachineCollection"]

# How long past the requested timeout the SDK keeps polling for the daemon to report the
# (reverted) timeout before giving up on its own (PYFT-007: no later than the timeout + 30 s).
_DRAIN_GRACE_SECONDS = 30.0


# admin API v3 ``DrainStatus.reason``: why a ``failed`` drain failed (``null`` otherwise).
_DRAIN_REASONS = ("timeout", "unsafe", "cancelled")


def _drain_timed_out(answer: Mapping[str, Any]) -> bool:
    """Whether a ``failed`` drain answer reports a timeout (``reason: "timeout"``) rather than
    an unsafe evacuation or a cancelled drain. Decided from the wire field alone, never from the
    message text (decision 30). A missing ``reason`` is ``null``; any other value is a malformed
    answer."""
    reason = answer.get("reason")
    if reason is not None and reason not in _DRAIN_REASONS:
        raise malformed("drain state", "reason must be one of " + ", ".join(_DRAIN_REASONS) + " or null", "reason")
    return reason == "timeout"


def _path(machine_id: str, suffix: str = "") -> str:
    return f"/v3/machines/{seg(check_opaque_id(machine_id, 'machine_id'))}{suffix}"


def _invite_default(transport: Transport) -> Literal["auto", "worker"]:
    """Ask each time, since the cluster can change policy or finish an upgrade."""
    try:
        answer = transport.request("GET", "/v3/machines:invite-default")
    except errors.ContainerAppsError as error:
        if error.status == 404 or isinstance(error, errors.NotFoundError):
            return "worker"
        raise
    role = object_of(answer, "invitation default").get("role")
    if role == "auto":
        return "auto"
    if role == "worker":
        return "worker"
    raise malformed("invitation default", 'role must be "worker" or "auto"', "role")


@masked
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
        state: MachineState | None = None,
    ) -> builtins.list[Machine]:
        """Every enrolled machine; ``labels`` and ``state`` filter the list."""
        query: builtins.list[tuple[str, QueryValue]] = list(label_query(labels))
        if state is not None:
            if state not in get_args(MachineState):
                raise invalid("state", "must be one of " + ", ".join(get_args(MachineState)))
            query.append(("state", state))
        items = self._transport.paginate("/v3/machines", query=query)
        return items_of(items, lambda item, path: Machine._from_wire(item, path=path))

    def get(self, machine_id: str) -> Machine:
        """The machine. Raises ``NotFoundError`` when it is not enrolled."""
        return Machine._from_wire(self._transport.request("GET", _path(machine_id)))

    def drain_status(self, machine_id: str) -> dict[str, Any]:
        """Read drain progress, including the longest remaining SIGTERM grace in milliseconds.

        worker_count excludes controllers and leaving workers.
        A null termination_remaining_ms means the machine did not answer the diagnostic poll.
        """
        return object_of(self._transport.request("GET", _path(machine_id, "/drain")), "drain state")

    def metrics(self, machine_id: str) -> Metrics:
        """Observed usage on the machine."""
        return Metrics._from_wire(self._transport.request("GET", _path(machine_id, "/metrics")))

    def pods(self, machine_id: str) -> builtins.list[Pod]:
        """The pods placed on the machine, job attempts included."""
        items = self._transport.paginate(_path(machine_id, "/pods"))
        return items_of(items, lambda item, path: Pod._from_wire(item, path=path))

    @scrubbed
    def invite(
        self,
        *,
        role: Literal["auto", "worker", "controller"] | None = None,
        labels: Mapping[str, str] | None = None,
        expires_in: Duration = "15m",
        max_uses: int = 1,
    ) -> Token:
        """Issues a join token; it never provisions a host.

        A single-use invitation without labels follows the cluster's default for this caller.
        For an owner on a new cluster this can be ``"auto"``, which permits the machine to
        become a controller. Use ``role="worker"`` for a host that must always stay a worker
        and ``role="controller"`` to require a controller. Labelled and multi-use invitations
        default to worker, as do invitations from older servers. The returned
        ``Token.bootstrap`` is a shell script that installs ``nca`` and joins, meant for
        cloud-init user-data. The token becomes usable only after the SDK has received its value
        and confirmed it; calling again after a ``TransportError`` is safe.
        """
        if role not in (None, "auto", "worker", "controller"):
            raise invalid("role", 'must be "auto", "worker" or "controller"')
        label_map = _check_labels(labels, "labels")
        if label_map and role not in (None, "worker"):
            raise invalid("labels", "only worker invites carry labels")
        if not isinstance(max_uses, int) or isinstance(max_uses, bool) or max_uses < 1:
            raise invalid("max_uses", "must be a positive integer")
        if role == "auto" and max_uses != 1:
            raise invalid("max_uses", "an automatic invitation can be used only once")
        lifetime = duration_ms(expires_in, "expires_in")
        if role is None:
            role = "worker" if label_map or max_uses != 1 else _invite_default(self._transport)
        body: dict[str, Any] = {
            "role": role,
            "labels": label_map,
            "expires_in": lifetime,
            "max_uses": max_uses,
        }
        return issue(self._transport, "/v3/machines:invite", body)

    @scrubbed
    def failed(self, shortage_id: str, message: str) -> None:
        """Says why no machine comes for a ``capacity.needed`` event; ``shortage_id`` is in the
        event's ``data``. For the code that starts machines (an infrastructure or admin key).

        ``message`` (1 to 1000 characters) tells the owner what to change, for example
        ``"AWS allows 32 vCPUs in this account and they are in use"``. It shows on the pods that
        wait, in ``cluster.machine_scale.get().problem`` and in one ``capacity.failed`` event. The
        same message again changes nothing. The cluster goes on asking, and the reason goes away
        when the shortage ends or a new machine joins.

        Raises ``NotFoundError`` when the shortage is over, which a responder can ignore.
        """
        path = f"/v3/shortages/{seg(check_opaque_id(shortage_id, 'shortage_id'))}:failed"
        # The cluster makes it one line: a reason often is the text of somebody else's error.
        if not isinstance(message, str) or not message.strip():
            raise invalid("message", "must say why, in at least one character")
        if len(message) > 1000:
            raise invalid("message", "must be at most 1000 characters")
        self._transport.request("POST", path, {"message": message}, write="repeatable", redact=[message])

    def label(self, machine_id: str, labels: Mapping[str, str | None]) -> None:
        """Sets the machine's labels; a ``None`` value deletes that label. Labels are for
        filtering, travel on usage records as ``machine_labels``, and never affect scheduling."""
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
        ``WaitTimeoutError``, and in both cases the cluster puts the machine back to ``active``.
        Refused (``ConflictError``) for a machine holding local persistent volumes. A completed
        drain leaves the machine ``draining`` until it is removed.

        The state is polled every half second. A poll that fails only because its retries ran out (no
        answer, ``503``, ``504``) is absorbed and polling goes on with back-off; any other error
        of a poll (``NotFoundError``, ``ForbiddenError``, a closed client...) ends the wait. If the
        daemon has not reported the end of the drain by the timeout plus 30 s, it raises
        ``WaitTimeoutError`` (with the last such poll error as its ``__cause__``); check
        ``machines.get()`` before acting on the machine then.
        """
        timeout_ms = None if timeout is None else duration_ms(timeout, "timeout")
        seconds = None if timeout_ms is None else timeout_ms / 1000
        started = time.monotonic()
        answer = object_of(
            self._transport.request("POST", _path(machine_id, ":drain"), {"timeout": timeout_ms}, write="repeatable"),
            "drain answer",
        )
        last_state: list[str] = []

        def settled(answer: dict[str, Any]) -> bool | None:
            """``True`` when the drain completed; raises when it failed; ``None`` while it runs."""
            state = answer.get("state")
            if not isinstance(state, str) or not state:
                # Without a state the drain can never be seen to end: a malformed answer, not a
                # reason to keep polling (forever, with timeout=None).
                raise malformed("drain state", "state is missing or not a string", "state")
            last_state[:] = [state]
            message = answer.get("message")
            detail = message if isinstance(message, str) and message else None
            if state == "completed":
                return True
            if state == "failed":
                text = detail or "the drain failed"
                if _drain_timed_out(answer):
                    raise errors.WaitTimeoutError(f"draining machine {machine_id} timed out: {text}; it is active again")
                raise errors.ConflictError(f"draining machine {machine_id} failed: {text}; it is active again")
            if state == "none":
                raise errors.ConflictError(f"machine {machine_id} has no drain in progress")
            return None

        # The ``:drain`` answer is the first poll: its verdict quotes the wire ``message`` too, so
        # it is masked exactly as ``wait_until`` masks every later poll's.
        try:
            if settled(answer):
                return
        except errors.ContainerAppsError as error:
            self._transport.mask_error(error)
            raise

        def poll(budget: float | None) -> bool | None:
            data = self._transport.request("GET", _path(machine_id, "/drain"), budget=budget)
            return settled(object_of(data, "drain state"))

        def expired() -> errors.ContainerAppsError:
            return errors.WaitTimeoutError(
                f"draining machine {machine_id} is still {last_state[0]} {_DRAIN_GRACE_SECONDS:g} s after its "
                f"timeout ({timeout}); check machines.get() before acting on it"
            )

        deadline = None if seconds is None else started + seconds + _DRAIN_GRACE_SECONDS
        wait_until(self._transport, poll, deadline=deadline, expired=expired, poll_first=False)

    def remove(self, machine_id: str, *, force: bool = False) -> None:
        """Forgets the machine (idempotent for a missing one). It does not terminate a VM.
        Without ``force`` the machine must be drained and empty, or unreachable; ``force=True``
        fences an unreachable machine and is for explicit recovery, not scale-in."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if check_flag(force, "force"):
            query.append(("force", True))
        self._transport.request("DELETE", _path(machine_id), query=query, write="repeatable")
