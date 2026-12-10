"""``cluster.volumes`` (plan: ``cluster/app/volumes.md``; wire: ``docs/api/v2.md`` §11.2, §11.5)."""

from __future__ import annotations

import builtins
from typing import Any

from ._common import check_dns_id, check_opaque_id, check_text, items_of, object_of, spec_from_wire
from ._transport import QueryValue, Transport, seg
from ._units import invalid
from .specs import Volume
from .status import VolumeStatus

__all__ = ["VolumeCollection"]


def _volume_of(item: Any, what: str) -> Volume:
    """The ``volume`` of a ``{"app_id", "path", "volume"}`` answer."""
    return spec_from_wire(Volume, object_of(item, what).get("volume"), what)


def _answer_path(volume_id: str, verb: str) -> str:
    return f"/v2/volumes/{seg(check_opaque_id(volume_id, 'volume_id'))}:{verb}"


class VolumeCollection:
    """``cluster.volumes``: volume declarations (read-only here; they change only through
    ``apps.deploy()``), their per-slot status, and the answers a volume handler sends. Obtained
    from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"VolumeCollection({self._transport.endpoint!r})"

    def list(self, *, app_id: str | None = None) -> builtins.list[Volume]:
        """The declared volumes of every app, or of ``app_id``."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if app_id is not None:
            query.append(("app_id", check_dns_id(app_id, "app_id")))
        items = self._transport.paginate("/v2/volumes", query=query)
        return items_of(items, lambda item, path: _volume_of(item, f"Volume ({path})"))

    def get(self, app_id: str, name: str) -> Volume:
        """The declaration of the app's volume ``name``. Raises ``NotFoundError`` when absent."""
        path = f"/v2/apps/{seg(check_dns_id(app_id, 'app_id'))}/volumes/{seg(check_dns_id(name, 'name'))}"
        return _volume_of(self._transport.request("GET", path), "Volume")

    def status(self, app_id: str, name: str) -> builtins.list[VolumeStatus]:
        """Placement and health of the volume: one entry per replica slot of a persistent
        volume, one entry for a shared volume."""
        path = f"/v2/apps/{seg(check_dns_id(app_id, 'app_id'))}/volumes/{seg(check_dns_id(name, 'name'))}/status"
        items = self._transport.paginate(path)
        return items_of(items, lambda item, item_path: VolumeStatus._from_wire(item, path=item_path))

    # ── handler answers (infrastructure-scoped key; idempotent) ─────────────────────────────

    def ready(
        self,
        volume_id: str,
        *,
        external_id: str,
        nfs: str | None = None,
        device: str | None = None,
    ) -> None:
        """Answers ``volume.create`` or ``volume.attach``: the disk or export ``external_id`` is
        ready. ``nfs`` (``"host:/path"``) for a shared volume; ``device`` (an absolute path) for a
        persistent disk that cannot be found by ``external_id``. An answer for a superseded
        request is ignored."""
        body: dict[str, Any] = {
            "external_id": check_text(external_id, "external_id", max_length=1024),
            "nfs": None if nfs is None else check_text(nfs, "nfs", max_length=4096),
            "device": None,
        }
        if nfs is not None and ":" not in nfs:
            raise invalid("nfs", 'must be "host:/path"')
        if device is not None:
            if not check_text(device, "device", max_length=4096).startswith("/"):
                raise invalid("device", "must be an absolute device path such as \"/dev/sdf\"")
            body["device"] = device
        self._transport.request("POST", _answer_path(volume_id, "ready"), body, write="repeatable")

    def detached(self, volume_id: str) -> None:
        """Answers ``volume.detach``: the disk is detached and kept."""
        self._transport.request("POST", _answer_path(volume_id, "detached"), {}, write="repeatable")

    def resized(self, volume_id: str) -> None:
        """Answers ``volume.resize``: the disk has its new size; the host grows the filesystem."""
        self._transport.request("POST", _answer_path(volume_id, "resized"), {}, write="repeatable")

    def deleted(self, volume_id: str) -> None:
        """Answers ``volume.delete``: the disk or export is deleted."""
        self._transport.request("POST", _answer_path(volume_id, "deleted"), {}, write="repeatable")

    def failed(self, volume_id: str, message: str) -> None:
        """Reports that the request cannot be done (quota, unknown zone, ...): the volume goes
        ``failed`` with ``message`` and its pod stays pending until a redeploy retries."""
        if not isinstance(message, str) or not message.strip():
            raise invalid("message", "must be a non-empty string")
        body = {"message": message}
        self._transport.request("POST", _answer_path(volume_id, "failed"), body, write="repeatable")
