"""``cluster.apps`` (plan: ``cluster/app.md``; wire: ``docs/api/v3.md``)."""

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
    duration_ms,
    check_flag,
    check_limit,
    check_opaque_id,
    check_share,
    items_of,
    label_query,
    masked,
    spec_from_wire,
    timestamp_ms,
    written_result,
)
from ._deployment import Deployment
from ._transport import QueryValue, Transport, seg
from ._units import Duration, invalid
from .specs import App, _check_image
from .status import AppStatus, Change, Metrics, Pod, Revision, RolloutStatus, Source, _Wire

__all__ = ["AppCollection"]

_METRIC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_:]{0,127}")


def _path(app_id: str, suffix: str = "") -> str:
    return f"/v3/apps/{seg(check_dns_id(app_id, 'app_id'))}{suffix}"


@masked
class AppCollection:
    """``cluster.apps``: deploy, inspect and operate apps. Obtained from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"AppCollection({self._transport.endpoint!r})"

    # ── declarations ────────────────────────────────────────────────────────────────────────

    def list(self, *, labels: Mapping[str, str] | None = None) -> builtins.list[App]:
        """Every app, as its stored declaration; ``labels`` keeps only apps carrying all of them."""
        items = self._transport.paginate("/v3/apps", query=label_query(labels))
        return items_of(items, lambda item, path: spec_from_wire(self._transport, App, item, f"App ({path})"))

    def get(self, app_id: str) -> App:
        """The app's stored declaration. Raises ``NotFoundError`` when it does not exist."""
        return spec_from_wire(self._transport, App, self._transport.request("GET", _path(app_id)), "App")

    def remove(
        self, app_id: str, *, disconnect: bool = False, if_version: int | None = None,
    ) -> builtins.list[Change]:
        """Remove an app. With disconnect, revoke incoming grants in the same commit."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if check_flag(disconnect, "disconnect"):
            query.append(("disconnect", True))
        data = self._transport.request(
            "DELETE", _path(app_id), query=query, write="repeatable", if_match=if_version,
        )
        if data is None or (isinstance(data, dict) and "changes" not in data):
            return []
        return items_of(_Wire(data, "", "Removal").items("changes"),
                        lambda item, path: Change._from_wire(item, path=path))

    def sources(self, app_id: str) -> builtins.list[Source]:
        """List app and job grants to this app's primary port."""
        items = self._transport.paginate(_path(app_id, "/sources"))
        return items_of(items, lambda item, path: Source._from_wire(item, path=path))

    def set_max_runtime(self, app_id: str, duration: Duration | None) -> None:
        """Override the running activation's total duration. None clears the limit."""
        body = {"max_runtime": None if duration is None else duration_ms(duration, "duration")}
        self._transport.request("POST", _path(app_id, ":set-max-runtime"), body, write="repeatable")

    def start(self, app_id: str) -> None:
        """Resumes an explicitly stopped app."""
        self._transport.request("POST", _path(app_id, ":start"), {}, write="repeatable")

    def stop(self, app_id: str) -> None:
        """Stop all replicas while retaining the declaration and durable data."""
        self._transport.request("POST", _path(app_id, ":stop"), {}, write="repeatable")

    def restart(self, app_id: str) -> Deployment:
        """Starts a new rolling generation with the same declaration revision.

        Not repeatable: if the outcome is unknown after the retries it raises
        ``UnknownOutcomeError``; check ``apps.status(app_id).generation`` before calling again.
        """
        data = self._transport.request("POST", _path(app_id, ":restart"), {}, write="non_repeatable")
        return written_result(lambda: Deployment._from_wire(data, self._transport))

    def promote(self, app_id: str, to: int | None = None) -> RolloutStatus:
        """Gives the new version to more visitors now: those of the next step, or exactly ``to`` percent.

        A share given with ``to`` stays until the next ``promote``. It may be lower than now, and
        100 is everybody. Returns the rollout as it is afterwards. Raises ``ConflictError`` when
        no rollout with steps is in progress or everybody has the new version already.

        Not repeatable: if the outcome is unknown after the retries it raises
        ``UnknownOutcomeError``; check ``apps.status(app_id).rollout`` before calling again.
        """
        body = {} if to is None else {"to": check_share(to, "to")}
        data = self._transport.request("POST", _path(app_id, ":promote"), body, write="non_repeatable")
        return written_result(lambda: RolloutStatus._from_wire(data))

    def rollback(
        self, app_id: str, revision: int | None = None, *, if_version: int | None = None,
    ) -> Deployment:
        """Goes back to the version before: within a second while its pods are there, else by deploying it.

        With ``revision`` (from :meth:`history`) it deploys the declaration and the pinned images
        of that revision. Either way they become a new revision, and nothing goes through the
        steps of a :class:`Rollout`. Raises ``ConflictError`` when there is no version to go back to.

        Not repeatable: if the outcome is unknown after the retries it raises
        ``UnknownOutcomeError``; check :meth:`history` before calling again.
        """
        if revision is not None and (not isinstance(revision, int) or isinstance(revision, bool) or revision < 0):
            raise invalid("revision", "must be a nonnegative integer revision")
        data = self._transport.request(
            "POST",
            _path(app_id, ":rollback"),
            {} if revision is None else {"revision": revision},
            write="non_repeatable",
            if_match=if_version,
        )
        return written_result(lambda: Deployment._from_wire(data, self._transport))

    def redeploy(self, app_id: str, *, image: str | None = None, if_version: int | None = None) -> Deployment:
        """Deploys the app's stored declaration with the newest image behind its tag, or with ``image``.

        A deploy pins a tag to the image behind it, so deploying the same declaration again
        changes nothing. This looks the tag up again and always starts a rollout, through the
        steps of a :class:`Rollout`, also when the image is the same. Everything else stays as
        declared, the credentials of a private image included, so ``image`` has to be on the same
        registry then.

        Not repeatable: if the outcome is unknown after the retries it raises
        ``UnknownOutcomeError``; check :meth:`history` before calling again.
        """
        data = self._transport.request(
            "POST",
            _path(app_id, ":redeploy"),
            {} if image is None else {"image": _check_image(image, "image")},
            write="non_repeatable",
            if_match=if_version,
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
        """The app replicas, including unplaced pending pods."""
        items = self._transport.paginate(_path(app_id, "/pods"))
        return items_of(items, lambda item, path: Pod._from_wire(item, path=path))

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
        """The app's logs, best effort: every current app pod, or one pod (``pod_id``). ``tail``: the last lines per pod before following (``None``:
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
