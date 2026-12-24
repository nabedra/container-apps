"""Shared volumes: one folder each on the owner's EFS file system, behind an access point that marks
whose it is. The daemon makes the folder when it mounts it for the first time."""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from nabedra_container_apps import Event

from .aws import Aws, log, once, tag_list
from .refusals import Refused, code_of, explain
from .settings import VolumeSettings


class MissingEfs(Refused):
    """Shared storage was requested without a configured file system."""


class Folders:
    def __init__(self, aws: Aws, settings: VolumeSettings, event: Event) -> None:
        self.aws = aws
        self.settings = settings
        self.event = event

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        system = self._system()
        point = self._find(system, data["volume_id"])
        if point is None:
            point = self._make(system, data)
            log("created an EFS access point")
        return {"external_id": point["AccessPointId"], "nfs": self._nfs(data)}

    def attach(self, data: dict[str, Any]) -> dict[str, Any]:
        """Nothing to do in AWS: every machine mounts it over the network."""
        return {"external_id": data["external_id"], "nfs": self._nfs(data)}

    def detach(self, data: dict[str, Any]) -> dict[str, Any]:
        return {}

    def resize(self, data: dict[str, Any]) -> dict[str, Any]:
        return {}  # an EFS folder has no size

    def delete(self, data: dict[str, Any]) -> dict[str, Any]:
        """Ends the access point. The files stay: AWS has no call that deletes a folder."""
        if data.get("external_id"):
            try:
                self.aws.efs.delete_access_point(AccessPointId=data["external_id"])
            except ClientError as error:
                if code_of(error) != "AccessPointNotFound":
                    raise
        return {}

    def _system(self) -> str:
        if self.settings.efs is None:
            raise MissingEfs("aws.Volumes has no EFS file system for shared volumes; make one in AWS and set efs= to its ID")
        return self.settings.efs

    def _path(self, data: dict[str, Any]) -> str:
        return f"/nca/{self.event.cluster_id}/{data['volume_id']}"

    def _nfs(self, data: dict[str, Any]) -> str:
        return f"{self._system()}.efs.{self.aws.region}.{self.aws.dns_suffix}:{self._path(data)}"

    def _find(self, system: str, volume_id: str) -> dict[str, Any] | None:
        for page in self._explained(lambda: list(
                self.aws.efs.get_paginator("describe_access_points").paginate(FileSystemId=system)), system):
            for point in page["AccessPoints"]:
                tags = {t["Key"]: t["Value"] for t in point.get("Tags", [])}
                if tags.get("nca-cluster") == self.event.cluster_id and tags.get("nca-volume") == volume_id and \
                        point.get("LifeCycleState") not in ("deleting", "deleted"):
                    return point
        return None

    def _make(self, system: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._explained(lambda: self.aws.efs.create_access_point(
            ClientToken=once(self.event.cluster_id, str(data["request_id"])), FileSystemId=system,
            RootDirectory={"Path": self._path(data), "CreationInfo": {
                "OwnerUid": 0, "OwnerGid": 0, "Permissions": "0777"}},
            Tags=tag_list({**self.settings.tags, "nca-cluster": self.event.cluster_id, "nca-volume": data["volume_id"],
                           "nca-app": data["app_id"], "nca-name": data["name"]})), system)

    def _explained(self, call: Any, system: str) -> Any:
        try:
            return call()
        except ClientError as error:
            raise explain(error, "volumes.json", {
                "FileSystemNotFound": f"AWS has no EFS file system {system} in {self.aws.region}; correct efs= of aws.Volumes",
                "IncorrectFileSystemLifeCycleState": f"the EFS file system {system} isn't available in AWS; look at its state "
                                                     f"there",
                "AccessPointLimitExceeded": f"the EFS file system {system} has as many access points as AWS allows; ask AWS for "
                                            f"more under Service Quotas, EFS, or use another file system",
            }) from None
