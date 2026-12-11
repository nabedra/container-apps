"""``cluster.crons`` and ``cluster.crons.runs`` (plan: ``cluster/crons.md``; wire:
``docs/api/v2.md`` §7.3, §11.10)."""

from __future__ import annotations

import builtins
import time
from typing import get_args

from . import errors
from ._common import (
    LogStream,
    check_dns_id,
    check_flag,
    check_limit,
    check_opaque_id,
    items_of,
    spec_from_wire,
    timeout_seconds,
    wait_until,
    written_result,
)
from ._deployment import Deployment
from ._transport import QueryValue, Transport, seg
from ._units import Timeout, invalid
from .specs import Cron
from .status import CronRun, RunState

__all__ = ["CronCollection", "CronRunCollection"]

# v2.md §11.10: ``runs.wait`` polls the run every second.
_WAIT_POLL_SECONDS = 1.0
_ACTIVE: tuple[str, ...] = ("pending", "running")


def _cron_path(cron_id: str, suffix: str = "") -> str:
    return f"/v2/crons/{seg(check_dns_id(cron_id, 'cron_id'))}{suffix}"


def _run_path(run_id: str, suffix: str = "") -> str:
    return f"/v2/runs/{seg(check_opaque_id(run_id, 'run_id'))}{suffix}"


class CronRunCollection:
    """``cluster.crons.runs``: individual runs of crons. Obtained from ``cluster.crons``.
    ``trigger`` takes the parent cron's ``cron_id``; every other method takes a ``run_id``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"CronRunCollection({self._transport.endpoint!r})"

    def trigger(self, cron_id: str) -> CronRun:
        """Starts a new run of the cron now (allowed while the cron is paused).

        A cron has no concurrency limit: every trigger, like every scheduled occurrence, is a run
        of its own, also while other runs of the cron are pending or running, and no run is
        stopped or refused because another one is active.

        Not repeatable: a lost answer is retried without creating a second run, but if the
        outcome is still unknown when the retries run out it raises ``UnknownOutcomeError``;
        check ``runs.list(cron_id)`` before triggering again.
        """
        data = self._transport.request("POST", _cron_path(cron_id, "/runs"), {}, write="non_repeatable")
        return written_result(lambda: CronRun._from_wire(data))

    def list(
        self,
        cron_id: str | None = None,
        *,
        state: RunState | None = None,
        limit: int | None = None,
    ) -> builtins.list[CronRun]:
        """Runs, newest first: of one cron or of all, in one ``state`` (``"running"`` lists the
        active runs), at most ``limit``."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if cron_id is not None:
            query.append(("cron_id", check_dns_id(cron_id, "cron_id")))
        if state is not None:
            if state not in get_args(RunState):
                raise invalid("state", "must be one of " + ", ".join(get_args(RunState)))
            query.append(("state", state))
        items = self._transport.paginate("/v2/runs", query=query, limit=check_limit(limit))
        return items_of(items, lambda item, path: CronRun._from_wire(item, path=path))

    def get(self, run_id: str) -> CronRun:
        """The run. Raises ``NotFoundError`` when absent."""
        return CronRun._from_wire(self._transport.request("GET", _run_path(run_id)))

    def cancel(self, run_id: str) -> None:
        """Cancels the run (idempotent; a finished run is left as it is)."""
        self._transport.request("POST", _run_path(run_id, ":cancel"), {}, write="repeatable")

    def wait(self, run_id: str, *, timeout: Timeout | None = "5m") -> CronRun:
        """Polls the run every second until it is ``succeeded``, ``failed`` or ``cancelled`` and
        returns it. Raises ``TimeoutError`` if it is still pending or running when ``timeout``
        (a ``Duration`` or numeric seconds; ``None``: no deadline) passes.

        Before the deadline it raises only for an answer waiting cannot change
        (``NotFoundError``, ``AuthenticationError``, ``ForbiddenError``, any other error answer or a
        malformed one, ``TransportError`` for a closed client). A poll that fails only because its
        retries ran out (no answer, ``503``, ``504``) is absorbed and polling goes on with
        back-off; the ``TimeoutError`` at the deadline then carries the last such error as its
        ``__cause__``."""
        path = _run_path(run_id)
        seconds = timeout_seconds(timeout)
        deadline = None if seconds is None else time.monotonic() + seconds
        seen: list[CronRun] = []

        def poll(budget: float | None) -> CronRun | None:
            run = CronRun._from_wire(self._transport.request("GET", path, budget=budget))
            seen[:] = [run]
            return run if run.state not in _ACTIVE else None

        def expired() -> errors.ContainerAppsError:
            if not seen:
                return errors.TimeoutError(f"run {run_id}: no poll got an answer within {timeout}")
            run = seen[0]
            return errors.TimeoutError(f"run {run.id} of cron {run.cron_id} is still {run.state} after {timeout}")

        return wait_until(self._transport, poll, interval=_WAIT_POLL_SECONDS, deadline=deadline, expired=expired)

    def logs(self, run_id: str, *, follow: bool = False, tail: int | None = None) -> LogStream:
        """The logs of the run's latest attempt, best effort. ``tail``: the last lines before
        following. Returns an iterator of :class:`Log` holding its own connection: use it in a
        ``with`` block or call ``close()`` when you stop early."""
        path = _run_path(run_id, "/logs")
        query: builtins.list[tuple[str, QueryValue]] = []
        if check_flag(follow, "follow"):
            query.append(("follow", True))
        if tail is not None:
            if not isinstance(tail, int) or isinstance(tail, bool) or tail < 0:
                raise invalid("tail", "must be a nonnegative integer or None")
            query.append(("tail", tail))
        return LogStream(self._transport.stream(path, query=query, replace_invalid=True))


class CronCollection:
    """``cluster.crons``: cron definitions. Obtained from ``Cluster``. Runs live under
    :attr:`runs`."""

    runs: CronRunCollection

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self.runs = CronRunCollection(transport)

    def __repr__(self) -> str:
        return f"CronCollection({self._transport.endpoint!r})"

    def list(self) -> builtins.list[Cron]:
        """Every cron, as its stored declaration."""
        items = self._transport.paginate("/v2/crons")
        return items_of(items, lambda item, path: spec_from_wire(Cron, item, f"Cron ({path})"))

    def get(self, cron_id: str) -> Cron:
        """The cron's stored declaration. Raises ``NotFoundError`` when absent."""
        return spec_from_wire(Cron, self._transport.request("GET", _cron_path(cron_id)), "Cron")

    def deploy(self, cron: Cron, *, expected_revision: int | None = None) -> Deployment:
        """Creates or updates the cron's definition (identical state is a no-op). It runs only on
        its schedule or through ``runs.trigger()``."""
        if not isinstance(cron, Cron):
            raise invalid("cron", "must be a Cron")
        data = self._transport.request(
            "PUT", _cron_path(cron.cron_id), cron.to_dict(), write="repeatable", if_match=expected_revision
        )
        return Deployment._from_wire(data, self._transport)

    def remove(self, cron_id: str, *, expected_revision: int | None = None) -> None:
        """Removes the cron (idempotent for a missing one). Raises ``ConflictError`` while a run
        is pending or running."""
        self._transport.request("DELETE", _cron_path(cron_id), write="repeatable", if_match=expected_revision)

    def pause(self, cron_id: str) -> None:
        """Stops scheduling new occurrences (operational state, not a declaration change). Runs
        already pending or running go on, and ``runs.trigger`` still works. Pausing is the only
        way to hold a cron: stopping its app does not affect it."""
        self._transport.request("POST", _cron_path(cron_id, ":pause"), {}, write="repeatable")

    def resume(self, cron_id: str) -> None:
        """Resumes scheduling at the next occurrence; nothing missed is replayed."""
        self._transport.request("POST", _cron_path(cron_id, ":resume"), {}, write="repeatable")
