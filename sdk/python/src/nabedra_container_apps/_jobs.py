"""``cluster.jobs`` and ``cluster.jobs.runs`` (plan: ``cluster/jobs.md``; wire:
``docs/api/v3.md`` §7.3, §11.10)."""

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
    masked,
    spec_from_wire,
    timeout_seconds,
    wait_until,
    written_result,
)
from ._transport import QueryValue, Transport, seg
from ._units import Timeout, invalid
from .specs import Job
from .status import JobRun, RunState

__all__ = ["JobCollection", "JobRunCollection"]

# admin API v3: ``runs.wait`` polls the run every second.
_WAIT_POLL_SECONDS = 1.0
_TERMINAL = ("succeeded", "failed", "cancelled", "skipped")


def _job_path(job_id: str, suffix: str = "") -> str:
    return f"/v3/jobs/{seg(check_dns_id(job_id, 'job_id'))}{suffix}"


def _run_path(run_id: str, suffix: str = "") -> str:
    return f"/v3/runs/{seg(check_opaque_id(run_id, 'run_id'))}{suffix}"


@masked
class JobRunCollection:
    """Read, follow and cancel logical job runs."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"JobRunCollection({self._transport.endpoint!r})"

    def list(
        self,
        job_id: str | None = None,
        *,
        state: RunState | None = None,
        limit: int | None = None,
    ) -> builtins.list[JobRun]:
        """Runs, newest first: of one job or of all, in one ``state`` (``"running"`` lists the
        active runs), at most ``limit``."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if job_id is not None:
            query.append(("job_id", check_dns_id(job_id, "job_id")))
        if state is not None:
            if state not in get_args(RunState):
                raise invalid("state", "must be one of " + ", ".join(get_args(RunState)))
            query.append(("state", state))
        items = self._transport.paginate("/v3/runs", query=query, limit=check_limit(limit))
        return items_of(items, lambda item, path: JobRun._from_wire(item, path=path))

    def get(self, run_id: str) -> JobRun:
        """The run. Raises ``NotFoundError`` when absent."""
        return JobRun._from_wire(self._transport.request("GET", _run_path(run_id)))

    def cancel(self, run_id: str) -> None:
        """Cancels the run (idempotent; a finished run is left as it is)."""
        self._transport.request("POST", _run_path(run_id, ":cancel"), {}, write="repeatable")

    def wait(self, run_id: str, *, timeout: Timeout | None = "5m") -> JobRun:
        """Polls the run every second until it succeeds, fails, is cancelled or is skipped and
        returns it. Raises ``WaitTimeoutError`` if it is still pending or running when ``timeout``
        (a ``Duration`` or numeric seconds; ``None``: no deadline) passes.

        Before the deadline it raises only for an answer waiting cannot change
        (``NotFoundError``, ``AuthenticationError``, ``ForbiddenError``, any other error answer or a
        malformed one, ``TransportError`` for a closed client). A poll that fails only because its
        retries ran out (no answer, ``503``, ``504``) is absorbed and polling goes on with
        back-off; the ``WaitTimeoutError`` at the deadline then carries the last such error as its
        ``__cause__``."""
        path = _run_path(run_id)
        seconds = timeout_seconds(timeout)
        deadline = None if seconds is None else time.monotonic() + seconds
        seen: list[JobRun] = []

        def poll(budget: float | None) -> JobRun | None:
            run = JobRun._from_wire(self._transport.request("GET", path, budget=budget))
            seen[:] = [run]
            return run if run.state in _TERMINAL else None

        def expired() -> errors.ContainerAppsError:
            if not seen:
                return errors.WaitTimeoutError(f"run {run_id}: no poll got an answer within {timeout}")
            run = seen[0]
            return errors.WaitTimeoutError(f"run {run.id} of job {run.job_id} is still {run.state} after {timeout}")

        return wait_until(self._transport, poll, interval=_WAIT_POLL_SECONDS, deadline=deadline, expired=expired)

    def logs(self, run_id: str, *, attempt: int | None = None, follow: bool = False, tail: int | None = None) -> LogStream:
        """The logs of the run's latest attempt, best effort. ``tail``: the last lines before
        following. Returns an iterator of :class:`Log` holding its own connection: use it in a
        ``with`` block or call ``close()`` when you stop early."""
        path = _run_path(run_id, "/logs")
        query: builtins.list[tuple[str, QueryValue]] = []
        if attempt is not None:
            query.append(("attempt", check_limit(attempt, "attempt")))
        if check_flag(follow, "follow"):
            query.append(("follow", True))
        if tail is not None:
            if not isinstance(tail, int) or isinstance(tail, bool) or tail < 0:
                raise invalid("tail", "must be a nonnegative integer or None")
            query.append(("tail", tail))
        return LogStream(self._transport.stream(path, query=query, replace_invalid=True))


@masked
class JobCollection:
    """``cluster.jobs``: job definitions. Obtained from ``Cluster``. Runs live under
    :attr:`runs`."""

    runs: JobRunCollection

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self.runs = JobRunCollection(transport)

    def __repr__(self) -> str:
        return f"JobCollection({self._transport.endpoint!r})"

    def list(self) -> builtins.list[Job]:
        """Every job, as its stored declaration."""
        items = self._transport.paginate("/v3/jobs")
        return items_of(items, lambda item, path: spec_from_wire(self._transport, Job, item, f"Job ({path})"))

    def get(self, job_id: str) -> Job:
        """The job's stored declaration. Raises ``NotFoundError`` when absent."""
        return spec_from_wire(self._transport, Job, self._transport.request("GET", _job_path(job_id)), "Job")

    def run(self, job_id: str) -> JobRun:
        """Start one logical run. A lost response retries with the same idempotency key."""
        data = self._transport.request("POST", _job_path(job_id, "/runs"), {}, write="non_repeatable")
        return written_result(lambda: JobRun._from_wire(data))

    def remove(self, job_id: str, *, if_version: int | None = None) -> None:
        """Removes the job (idempotent for a missing one). Raises ``ConflictError`` while a run
        is pending or running."""
        self._transport.request("DELETE", _job_path(job_id), write="repeatable", if_match=if_version)

    def pause(self, job_id: str) -> None:
        """Pause automatic triggers. Manual runs of scheduled jobs are still allowed."""
        self._transport.request("POST", _job_path(job_id, ":pause"), {}, write="repeatable")

    def resume(self, job_id: str) -> None:
        """Resumes scheduling at the next occurrence; nothing missed is replayed."""
        self._transport.request("POST", _job_path(job_id, ":resume"), {}, write="repeatable")
