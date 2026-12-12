"""Builds ``nca_v1`` API keys the way v2.md section 3 lays them out.

``nca_v1.<base64url(metadata_json)>.<base64url(secret)>``. The tests write keys themselves (never
through the SDK) so that a malformed key can be made in every way a key can be malformed.
"""

from __future__ import annotations

import base64
import json
import os
import ssl
from dataclasses import dataclass
from typing import Any, Iterable

__all__ = ["CLUSTER_ID", "MadeKey", "b64url", "make_key"]

CLUSTER_ID = "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10"


def b64url(raw: bytes, *, pad: bool = False) -> str:
    text = base64.urlsafe_b64encode(raw).decode("ascii")
    return text if pad else text.rstrip("=")


@dataclass(frozen=True)
class MadeKey:
    """A key and the pieces a leak scan looks for."""

    text: str
    meta_part: str
    secret_part: str
    cluster_id: str
    token_id: str

    def __str__(self) -> str:  # never print a key by accident
        return "<test key>"

    @property
    def leak_markers(self) -> tuple[str, ...]:
        """Strings that must never show up in an error, repr or request other than the
        Authorization header: the whole key, its secret part and its metadata part."""
        return (self.text, self.secret_part, self.meta_part)


def make_key(
    ca_pem: str,
    *,
    cluster_id: str = CLUSTER_ID,
    token_id: str = "4b1d0c9e7a21",
    ca_form: str = "pem",
    version: Any = 1,
    drop: Iterable[str] = (),
    meta_extra: dict[str, Any] | None = None,
    meta_override: dict[str, Any] | None = None,
    secret: bytes | None = None,
    pad: bool = False,
    prefix: str = "nca_v1",
) -> MadeKey:
    """A key for ``ca_pem``. ``ca_form``: ``pem``, ``der`` (base64 of DER, padded) or
    ``der_nopad``. ``drop`` removes metadata fields, ``meta_override`` replaces them."""
    if ca_form == "pem":
        ca_text = ca_pem
    else:
        der = ssl.PEM_cert_to_DER_cert(ca_pem)
        ca_text = base64.b64encode(der).decode("ascii")
        if ca_form == "der_nopad":
            ca_text = ca_text.rstrip("=")
    meta: dict[str, Any] = {
        "version": version,
        "cluster_id": cluster_id,
        "token_id": token_id,
        "ca_certificate": ca_text,
    }
    for name in drop:
        meta.pop(name, None)
    meta.update(meta_override or {})
    meta.update(meta_extra or {})
    meta_part = b64url(json.dumps(meta, separators=(",", ":")).encode("utf-8"), pad=pad)
    secret_part = b64url(os.urandom(32) if secret is None else secret, pad=pad)
    return MadeKey(f"{prefix}.{meta_part}.{secret_part}", meta_part, secret_part, cluster_id, token_id)
