"""AWS: :class:`IAM` credentials for private images in Amazon ECR."""

from __future__ import annotations

import re
from typing import Self

from ._units import JSON, invalid
from .specs import (
    _CREDENTIALS_AT,
    Secret,
    _call,
    _check_plain_text,
    _Credentials,
    _Fields,
    _field,
    _now,
    _read_secret_reference,
    _secret_reference,
)

__all__ = ["IAM"]

_REGION = re.compile(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+")


class IAM(_Credentials):
    """Amazon ECR credentials for a :class:`~nabedra_container_apps.PrivateImage` whose host is
    ``<account>.dkr.ecr.<region>.amazonaws.com``.

    ``IAM(access_key=..., secret_key=Secret("name"))``: a controller signs
    ``ecr:GetAuthorizationToken`` with the keys and hands the 12-hour pull password to the
    machine; the keys never leave the controllers. ``IAM()``: each machine signs the call with its
    own instance role and nothing is stored. ``region`` defaults to the one in the image host.
    Wire form: ``{"type": "aws_iam", "access_key": ..., "secret_key": {"secret": "<name>"} | null,
    "region": ...}``.
    """

    _ecr_only = True

    access_key: str | None
    secret_key: Secret | None
    region: str | None

    def __init__(
        self,
        *,
        access_key: str | None = None,
        secret_key: Secret | None = None,
        region: str | None = None,
    ) -> None:
        access_key = _now(access_key)
        if access_key is not None:
            _check_plain_text(
                access_key, f"{_CREDENTIALS_AT}.access_key",
                "must be an AWS access key ID: a non-empty string without spaces or control characters",
                max_length=128,
            )
        secret_key = _now(secret_key)
        if secret_key is not None:
            _secret_reference(secret_key, f"{_CREDENTIALS_AT}.secret_key")
        if access_key is not None and secret_key is None:
            raise invalid(f"{_CREDENTIALS_AT}.secret_key", "is required with access_key")
        if secret_key is not None and access_key is None:
            raise invalid(f"{_CREDENTIALS_AT}.access_key", "is required with secret_key")
        region = _now(region)
        if region is not None and (not isinstance(region, str) or _REGION.fullmatch(region) is None):
            raise invalid(f"{_CREDENTIALS_AT}.region", "must be an AWS region such as \"eu-west-1\"")
        self._set(access_key=access_key, secret_key=secret_key, region=region)

    def to_dict(self) -> JSON:
        return {
            "type": "aws_iam",
            "access_key": self.access_key,
            "secret_key": None if self.secret_key is None else self.secret_key.to_dict(),
            "region": self.region,
        }

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("type", "access_key", "secret_key", "region"))
        access_key = fields.get("access_key")
        secret_key = _read_secret_reference(fields.get("secret_key"), _field(path, "secret_key"))
        region = fields.get("region")
        return fields.build_absolute(path, lambda: cls(access_key=access_key, secret_key=secret_key, region=region))

    def __repr__(self) -> str:
        return _call(
            "IAM",
            [],
            [
                ("access_key", self.access_key, None),
                ("secret_key", self.secret_key, None),
                ("region", self.region, None),
            ],
        )
