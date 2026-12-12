"""``cluster.apps`` (plan: ``cluster/app.md``; wire: ``docs/api/v2.md`` §11.2)."""

from __future__ import annotations

import builtins
import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from ._common import (
    LogStream,
    check_dns_id,
    check_flag,
    check_limit,
    check_opaque_id,
    items_of,
    label_query,
    spec_from_wire,
    timestamp_ms,
    written_result,
)
from ._deployment import Deployment
from ._transport import QueryValue, Transport, seg
from ._units import invalid
from .specs import App
from .status import AppStatus, Delivery, Metrics, Pod, Revision

__all__ = ["AppCollection"]

_METRIC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_:]{0,127}")


def _path(app_id: str, suffix: str = "") -> str:
    return f"/v2/apps/{seg(check_dns_id(app_id, 'app_id'))}{suffix}"


class AppCollection:
    """``cluster.apps``: deploy, inspect and operate apps. Obtained from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"AppCollection({self._transport.endpoint!r})"

    # ── declarations ────────────────────────────────────────────────────────────────────────

    def list(self, *, labels: Mapping[str, str] | None = None) -> builtins.list[App]:
        """Every app, as its stored declaration; ``labels`` keeps only apps carrying all of them."""
        items = self._transport.paginate("/v2/apps", query=label_query(labels))
        return items_of(items, lambda item, path: spec_from_wire(App, item, f"App ({path})"))

    def get(self, app_id: str) -> App:
        """The app's stored declaration. Raises ``NotFoundError`` when it does not exist."""
        return spec_from_wire(App, self._transport.request("GET", _path(app_id)), "App")

    def deploy(
        self,
        app: App,
        *,
        refresh_images: bool = False,
        expected_revision: int | None = None,
    ) -> Deployment:
        """Creates or updates ``app`` (an upsert; identical effective state is a no-op).

        ``refresh_images=True`` re-resolves image tags to digests. ``expected_revision``: the
        cluster revision you read; the deploy fails with ``ConflictError`` if it changed since.
        Returns once committed; use ``Deployment.wait_ready()`` to wait for the rollout.
        """
        if not isinstance(app, App):
            raise invalid("app", "must be an App")
        query: list[tuple[str, QueryValue]] = []
        if check_flag(refresh_images, "refresh_images"):
            query.append(("refresh_images", True))
        data = self._transport.request(
            "PUT", _path(app.id), app.to_dict(), query=query, write="repeatable", if_match=expected_revision
        )
        return Deployment._from_wire(data, self._transport)

    def remove(self, app_id: str, *, expected_revision: int | None = None) -> None:
        """Removes the app (idempotent for a missing app). Retained volumes keep their data.
        Raises ``ConflictError`` while a connection or cron references the app."""
        self._transport.request("DELETE", _path(app_id), write="repeatable", if_match=expected_revision)

    # ── runtime operations ──────────────────────────────────────────────────────────────────

    def start(self, app_id: str) -> None:
        """Resumes an explicitly stopped app."""
        self._transport.request("POST", _path(app_id, ":start"), {}, write="repeatable")

    def stop(self, app_id: str) -> None:
        """Stops every pod and handler run of the app, keeping its declaration and data. Deploys do
        not resume it; only :meth:`start` does. Crons with this ``app_id`` are not affected: they
        keep their schedule (``crons.pause`` holds a cron)."""
        self._transport.request("POST", _path(app_id, ":stop"), {}, write="repeatable")

    def restart(self, app_id: str) -> Deployment:
        """Starts a new rolling generation with the same declaration revision.

        Not repeatable: if the outcome is unknown after the retries it raises
        ``UnknownOutcomeError``; check ``apps.status(app_id).generation`` before calling again.
        """
        data = self._transport.request("POST", _path(app_id, ":restart"), {}, write="non_repeatable")
        return written_result(lambda: Deployment._from_wire(data, self._transport))

    def rollback(self, app_id: str, revision: int, *, expected_revision: int | None = None) -> Deployment:
        """Deploys the app's declaration and pinned images of ``revision`` (from
        :meth:`history`) as a new revision.

        Not repeatable: if the outcome is unknown after the retries it raises
        ``UnknownOutcomeError``; check :meth:`history` before calling again.
        """
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise invalid("revision", "must be a nonnegative integer revision")
        data = self._transport.request(
            "POST",
            _path(app_id, ":rollback"),
            {"revision": revision},
            write="non_repeatable",
            if_match=expected_revision,
        )
        return written_result(lambda: Deployment._from_wire(data, self._transport))

    # ── runtime state ───────────────────────────────────────────────────────────────────────

    def status(self, app_id: str) -> AppStatus:
        """The app's reconciliation state for its current generation."""
        return AppStatus._from_wire(self._transport.request("GET", _path(app_id, "/status")))

    def metrics(self, app_id: str) -> Metrics:
        """Observed usage summed over the app's pods; ``custom`` holds the latest sample per name."""
        return Metrics._from_wire(self._transport.request("GET", _path(app_id, "/metrics")))

    def pods(self, app_id: str) -> builtins.list[Pod]:
        """The app's replicas, including the ones it should run that have no machine yet
        (``status="pending"``, ``machine_id=None``, the reason in ``message``), and its running
        handler-run pods (``Pod.kind``)."""
        items = self._transport.paginate(_path(app_id, "/pods"))
        return items_of(items, lambda item, path: Pod._from_wire(item, path=path))

    def deliveries(self, app_id: str, *, limit: int | None = None) -> builtins.list[Delivery]:
        """The app's handler runs, newest first (at most ``limit``)."""
        items = self._transport.paginate(_path(app_id, "/deliveries"), limit=check_limit(limit))
        return items_of(items, lambda item, path: Delivery._from_wire(item, path=path))

    def history(self, app_id: str, *, limit: int | None = None) -> builtins.list[Revision]:
        """The app's committed revisions, newest first (at most ``limit``)."""
        items = self._transport.paginate(_path(app_id, "/history"), limit=check_limit(limit))
        return items_of(items, lambda item, path: Revision._from_wire(item, path=path))

    def logs(
        self,
        app_id: str,
        *,
        follow: bool = False,
        pod_id: str | None = None,
        tail: int | None = None,
        stream: Literal["stdout", "stderr", "all"] = "all",
    ) -> LogStream:
        """The app's logs, best effort: every current app pod, or one pod (``pod_id``, which may
        be a handler-run pod). ``tail``: the last lines per pod before following (``None``:
        everything retained). ``follow=True`` keeps the stream open for new lines.

        Returns an iterator of :class:`Log` that holds its own connection: use it in a ``with``
        block or call ``close()`` when you stop early.
        """
        path = _path(app_id, "/logs")
        query: list[tuple[str, QueryValue]] = []
        if check_flag(follow, "follow"):
            query.append(("follow", True))
        if pod_id is not None:
            query.append(("pod_id", check_opaque_id(pod_id, "pod_id")))
        if tail is not None:
            if not isinstance(tail, int) or isinstance(tail, bool) or tail < 0:
                raise invalid("tail", "must be a nonnegative integer or None")
            query.append(("tail", tail))
        if stream not in ("stdout", "stderr", "all"):
            raise invalid("stream", 'must be "stdout", "stderr" or "all"')
        if stream != "all":
            query.append(("stream", stream))
        return LogStream(self._transport.stream(path, query=query, replace_invalid=True))

    def metrics_push(
        self,
        app_id: str,
        name: str,
        value: float,
        *,
        pod_id: str | None = None,
        timestamp: datetime | None = None,
    ) -> None:
        """Submits one sample of a custom metric for ``Metric.custom(source="external")`` rules.

        ``pod_id`` attributes it to one pod (``None``: a global sample); ``timestamp`` defaults to
        the time the cluster receives it. A sample with the same app, name, pod and timestamp
        replaces the previous one, so a retry never counts twice.
        """
        if not isinstance(name, str) or _METRIC_NAME.fullmatch(name) is None:
            raise invalid("name", "must be a metric name of letters, digits, '_' and ':' (at most 128, not starting with a digit)")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise invalid("value", "must be a number")
        try:
            number = float(value)
        except OverflowError:
            raise invalid("value", "is too large") from None
        if not math.isfinite(number):
            raise invalid("value", "must be a finite number")
        body: dict[str, Any] = {
            "name": name,
            "value": number,
            "pod_id": None if pod_id is None else check_opaque_id(pod_id, "pod_id"),
            "timestamp": None if timestamp is None else timestamp_ms(timestamp, "timestamp"),
        }
        self._transport.request("POST", _path(app_id, "/metrics"), body, write="repeatable")
