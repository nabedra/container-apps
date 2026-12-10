"""``cluster.images`` (plan: ``cluster/app/pod_spec.md``; wire: ``docs/api/v2.md`` §11.3)."""

from __future__ import annotations

from ._common import object_of
from ._transport import Transport
from .errors import ContainerAppsError
from .specs import _check_image

__all__ = ["ImageCollection"]


class ImageCollection:
    """``cluster.images``: registry lookups. Obtained from ``Cluster``. Building and pushing
    images is outside the SDK."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"ImageCollection({self._transport.endpoint!r})"

    def resolve(self, image: str) -> str:
        """The digest-pinned reference of ``image`` (``repo@sha256:...``), resolved with the
        registry login whose host matches."""
        reference = _check_image(image, "image")
        data = object_of(self._transport.request("POST", "/v2/images:resolve", {"image": reference}), "image")
        pinned = data.get("image")
        if not isinstance(pinned, str) or not pinned:
            raise ContainerAppsError("the cluster sent a malformed image answer: image is missing", code="invalid_response")
        return pinned
