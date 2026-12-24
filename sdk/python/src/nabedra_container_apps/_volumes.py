"""Physical volume inventory and request-scoped provider replies."""

from __future__ import annotations

import builtins
import re

from ._common import check_dns_id, check_opaque_id, check_text, items_of, masked, scrubbed
from ._transport import QueryValue, Transport, seg
from ._units import invalid
from .status import VolumeStatus

__all__ = ["VolumeCollection"]


def _path(volume_id: str) -> str:
    return f"/v3/volumes/{seg(check_opaque_id(volume_id, 'volume_id'))}"


def _answer_path(request_id: str, action: str) -> str:
    return f"/v3/volumes/{seg(check_opaque_id(request_id, 'request_id'))}:{action}"


@masked
class VolumeCollection:
    """Inspect physical disks, dispose of retained data and answer provider requests."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def list(self, *, state: str | None = None, app_id: str | None = None) -> builtins.list[VolumeStatus]:
        """Include detached and retained volumes even after their app was removed."""
        query: builtins.list[tuple[str, QueryValue]] = []
        if state is not None:
            query.append(("state", check_text(state, "state")))
        if app_id is not None:
            query.append(("app_id", check_dns_id(app_id, "app_id")))
        items = self._transport.paginate("/v3/volumes", query=query)
        return items_of(items, lambda item, path: VolumeStatus._from_wire(item, path=path))

    def get(self, volume_id: str) -> VolumeStatus:
        """Fetch the physical record by its opaque ID."""
        return VolumeStatus._from_wire(self._transport.request("GET", _path(volume_id)))

    def remove(self, volume_id: str) -> None:
        """Request irreversible disposal of a retained volume. Cleanup may still be pending."""
        self._transport.request("DELETE", _path(volume_id), write="repeatable")

    def done(
        self,
        request_id: str,
        *,
        external_id: str | None = None,
        nfs: str | None = None,
        device: str | None = None,
        initialize_ebs: str | None = None,
    ) -> None:
        """Confirm one request. The controller checks identity, operation and backing type.

        Only for a persistent create advertising can_initialize_ebs, pass its request ID
        as initialize_ebs to authorize a destructive first format. Verify a fresh encrypted
        EBS disk without a snapshot and its first attachment to the requested machine first.
        """
        path = _answer_path(request_id, "done")
        body = {}
        if external_id is not None:
            body["external_id"] = check_text(external_id, "external_id")
        if initialize_ebs is not None:
            if (
                check_opaque_id(initialize_ebs, "initialize_ebs") != request_id
                or external_id is None
                or not re.fullmatch(r"vol-[0-9a-f]{17}", external_id)
                or nfs is not None
                or device is not None
            ):
                raise invalid("initialize_ebs", "requires the request ID and only a new EBS external_id")
            body["initialize_ebs"] = initialize_ebs
        if nfs is not None:
            if external_id is None or not re.fullmatch(r"[^\s:]+:/\S*", check_text(nfs, "nfs", max_length=4096)):
                raise invalid("nfs", "requires external_id and a host:/path address")
            body["nfs"] = nfs
        if device is not None:
            if external_id is None or nfs is not None:
                raise invalid("device", "requires a block device external_id without nfs")
            if not re.fullmatch(r"/dev/[a-zA-Z0-9._/-]+", check_text(device, "device", max_length=4096)) or any(
                p in ("", ".", "..") for p in device.split("/")[2:]
            ):
                raise invalid("device", "must be a normalized device path under /dev")
            body["device"] = device
        self._transport.request("POST", path, body, write="repeatable")

    @scrubbed
    def failed(self, request_id: str, message: str) -> None:
        """Record a permanent failure for the exact operation."""
        path = _answer_path(request_id, "failed")
        if not check_text(message, "message").strip():
            raise invalid("message", "must not be blank")
        self._transport.request("POST", path, {"message": message}, write="repeatable", redact=[message])
