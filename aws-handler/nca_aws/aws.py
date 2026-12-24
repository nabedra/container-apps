"""The connection to AWS: clients for the region and rights that ``nca`` gives a run."""

from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import botocore.session
from botocore.config import Config

from .refusals import Refused


def log(message: str) -> None:
    print(f"nca-aws: {message}", file=sys.stderr, flush=True)


class Aws:
    """One session. A client is made when it is first used, because each costs start time."""

    def __init__(self) -> None:
        self.region = (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "").strip()
        if not self.region:
            raise Refused("the helper doesn't know the AWS region: run the controllers on EC2, or set AWS_REGION in the "
                          "env of the job")
        # Throttled and failed calls are sent again a few times here; after that the cluster
        # starts the run again. A deployment can still choose its own values.
        os.environ.setdefault("AWS_RETRY_MODE", "standard")
        # Without keys in the environment the library asks the metadata service. On AWS's default it
        # doesn't answer a container, so one short try is enough.
        os.environ.setdefault("AWS_METADATA_SERVICE_TIMEOUT", "1")
        os.environ.setdefault("AWS_METADATA_SERVICE_NUM_ATTEMPTS", "1")
        self._session = botocore.session.get_session()
        if self._session.get_credentials() is None:
            raise Refused("the controllers have no rights on AWS: give their EC2 instances an IAM role with the policies "
                          "of the AWS helpers (aws-handler/policies)")
        self._clients: dict[str, Any] = {}

    def client(self, service: str) -> Any:
        if service not in self._clients:
            self._clients[service] = self._session.create_client(
                service, region_name=self.region, config=Config(connect_timeout=5, read_timeout=60))
        return self._clients[service]

    @property
    def ec2(self) -> Any:
        return self.client("ec2")

    @property
    def console(self) -> Any:
        """A missing diagnostic must not delay the next capacity report."""
        if "console" not in self._clients:
            self._clients["console"] = self._session.create_client(
                "ec2", region_name=self.region,
                config=Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 1}))
        return self._clients["console"]

    @property
    def efs(self) -> Any:
        return self.client("efs")

    @property
    def dns_suffix(self) -> str:
        return "amazonaws.com.cn" if self.region.startswith("cn-") else "amazonaws.com"


def aws_time(answer: dict[str, Any]) -> datetime:
    """When AWS wrote ``answer``. Ages of machines are measured with AWS's clock, not with the
    controller's, which may be wrong."""
    try:
        when = parsedate_to_datetime(answer["ResponseMetadata"]["HTTPHeaders"]["date"])
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return datetime.now(timezone.utc)


def once(cluster_id: str, request_id: str) -> str:
    """The idempotency token of a request: at most 64 characters, the same for every run of it."""
    owner = hashlib.sha256(cluster_id.encode()).hexdigest()[:16]
    token = f"nca-{owner}-{request_id}"
    return token if len(token) <= 64 else hashlib.sha256(token.encode()).hexdigest()


def tag_list(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"Key": key, "Value": value} for key, value in tags.items()]


def tag_map(item: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in item.get("Tags", [])}
