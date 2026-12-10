"""The AWS handler's ``volume.*`` runs: EBS volumes for persistent volumes, EFS access points for
shared ones, against moto (a fake EC2 / EFS API). NOT verified against a real AWS account.

Every request is run twice where it matters: the cluster delivers an event at least once, so the
second run must change nothing in AWS and answer the cluster again.
"""

from __future__ import annotations

import re
import unittest
from typing import Any

from .harness import REGION, HandlerCase, aws

VOLUME = "v-00000000000000a1"
ANSWER = r"/v2/volumes/[^/]+:(ready|detached|resized|deleted|failed)"


class VolumeCase(HandlerCase):
    def setUp(self) -> None:
        super().setUp()
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        self.instance = self.ec2.run_instances(
            ImageId=ami, MinCount=1, MaxCount=1, Placement={"AvailabilityZone": "us-east-1a"},
        )["Instances"][0]["InstanceId"]

    def data(self, **over: Any) -> dict[str, Any]:
        base = {"volume_id": VOLUME, "app_id": "db", "name": "data", "slot": 0, "type": "persistent",
                "labels": {}, "zone": "us-east-1a", "machine_id": "00000000000000b1",
                "instance_id": self.instance}
        base.update(over)
        return base

    def volume_run(self, verb: str, event_id: int = 301, data: dict[str, Any] | None = None, **env: str) -> Any:
        return self.run_handler(self.event(f"volume.{verb}", data or self.data(), event_id=event_id,
                                           app_id="db"), **env)

    def volumes(self) -> list[dict[str, Any]]:
        return [v for v in self.ec2.describe_volumes()["Volumes"] if v["State"] not in ("deleting", "deleted")]

    def mine(self) -> list[dict[str, Any]]:
        """EBS volumes of the test, leaving out the root volume of the instance."""
        return [v for v in self.volumes() if "nca-volume" in self.tags_of(v)]

    def answers(self) -> list[tuple[str, dict[str, Any]]]:
        out = []
        for request in self.api.requests("POST", ANSWER):
            verb = re.search(r":(\w+)$", request.path).group(1)  # type: ignore[union-attr]
            out.append((verb, request.json() if request.body else {}))
        return out

    def make_volume(self, *, size: int = 10, attach: bool = False, volume: str = VOLUME) -> str:
        ebs = self.ec2.create_volume(
            AvailabilityZone="us-east-1a", Size=size, VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": [
                {"Key": "nca-cluster", "Value": self.fake.cluster_id}, {"Key": "nca-volume", "Value": volume}]}],
        )["VolumeId"]
        if attach:
            self.ec2.attach_volume(VolumeId=ebs, InstanceId=self.instance, Device="/dev/sdf")
        return ebs

    def attached_to(self, ebs: str) -> list[str]:
        vol = self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]
        return [a["InstanceId"] for a in vol.get("Attachments", []) if a["State"] in ("attaching", "attached")]


class PersistentVolumes(VolumeCase):
    def test_create_makes_a_tagged_volume_attaches_it_and_answers_ready_and_is_repeatable(self) -> None:
        result = self.volume_run("create", data=self.data(size="10Gi"))
        self.assertExit(result)
        self.assertNoSecrets(result)
        (vol,) = self.mine()
        self.assertEqual((vol["Size"], vol["VolumeType"], vol["AvailabilityZone"]), (10, "gp3", "us-east-1a"))
        tags = self.tags_of(vol)
        self.assertEqual((tags["nca-cluster"], tags["nca-volume"], tags["nca-app"], tags["nca-name"]),
                         (self.fake.cluster_id, VOLUME, "db", "data"))
        self.assertEqual(tags["nca-event"], "301")
        self.assertEqual(self.attached_to(vol["VolumeId"]), [self.instance])
        self.assertEqual(self.answers(), [("ready", {"external_id": vol["VolumeId"], "nfs": None,
                                                     "device": None})])
        # the same event again: nothing new in AWS, the cluster is answered again
        again = self.volume_run("create", data=self.data(size="10Gi"))
        self.assertExit(again)
        self.assertNoSecrets(again)
        self.assertEqual([v["VolumeId"] for v in self.mine()], [vol["VolumeId"]])
        self.assertEqual(self.attached_to(vol["VolumeId"]), [self.instance])
        self.assertEqual(self.aws.count("CreateVolume"), 1)
        self.assertEqual(self.aws.count("AttachVolume"), 1)
        self.assertEqual(len(self.answers()), 2)
        self.assertEqual(self.answers()[1], self.answers()[0])
        # control: another volume id is another disk
        other = self.volume_run("create", event_id=302, data=self.data(volume_id="v-00000000000000a2"))
        self.assertExit(other)
        self.assertEqual(len(self.mine()), 2)

    def test_sizes_round_up_to_whole_gibibytes_and_never_below_one(self) -> None:
        for n, (size, gib) in enumerate([("512Mi", 1), ("1500Mi", 2), ("20Gi", 20), (None, 1)]):
            with self.subTest(size=size):
                vid = f"v-00000000000000b{n}"
                self.assertExit(self.volume_run("create", event_id=310 + n,
                                                data=self.data(volume_id=vid, size=size)))
                (vol,) = [v for v in self.mine() if self.tags_of(v)["nca-volume"] == vid]
                self.assertEqual(vol["Size"], gib)

    def test_attach_attaches_a_detached_volume_and_answers_ready_and_is_repeatable(self) -> None:
        ebs = self.make_volume()
        data = self.data(external_id=ebs)
        result = self.volume_run("attach", data=data)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertEqual(self.attached_to(ebs), [self.instance])
        self.assertEqual(self.answers(), [("ready", {"external_id": ebs, "nfs": None, "device": None})])
        again = self.volume_run("attach", data=data)
        self.assertExit(again)
        self.assertEqual(self.aws.count("AttachVolume"), 1, "attached twice")
        self.assertEqual(len(self.answers()), 2)

    def test_detach_detaches_and_answers_detached_and_is_repeatable(self) -> None:
        ebs = self.make_volume(attach=True)
        data = self.data(external_id=ebs, force=False)
        result = self.volume_run("detach", data=data)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertEqual(self.attached_to(ebs), [])
        self.assertEqual(self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]["State"], "available")
        self.assertEqual([a[0] for a in self.answers()], ["detached"])
        again = self.volume_run("detach", data=data)
        self.assertExit(again)
        self.assertEqual(self.aws.count("DetachVolume"), 1, "detached twice")
        self.assertEqual([a[0] for a in self.answers()], ["detached", "detached"])

    def test_resize_grows_the_volume_and_answers_resized_and_is_repeatable(self) -> None:
        ebs = self.make_volume(size=10, attach=True)
        data = self.data(external_id=ebs, size="20Gi")
        result = self.volume_run("resize", data=data)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertEqual(self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]["Size"], 20)
        self.assertEqual([a[0] for a in self.answers()], ["resized"])
        again = self.volume_run("resize", data=data)
        self.assertExit(again)
        self.assertEqual(self.aws.count("ModifyVolume"), 1, "modified twice")
        self.assertEqual([a[0] for a in self.answers()], ["resized", "resized"])
        # a volume never shrinks: a smaller target is answered, not applied
        small = self.volume_run("resize", data=self.data(external_id=ebs, size="5Gi"))
        self.assertExit(small)
        self.assertEqual(self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]["Size"], 20)

    def test_delete_detaches_deletes_and_answers_deleted_and_is_repeatable(self) -> None:
        ebs = self.make_volume(attach=True)
        data = self.data(external_id=ebs)
        result = self.volume_run("delete", data=data)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertEqual([v["VolumeId"] for v in self.mine()], [])
        self.assertEqual([a[0] for a in self.answers()], ["deleted"])
        # the redelivery finds it gone: still exit 0 and the answer again
        again = self.volume_run("delete", data=data)
        self.assertExit(again)
        self.assertNoSecrets(again)
        self.assertEqual([a[0] for a in self.answers()], ["deleted", "deleted"])

    def test_a_permanent_aws_error_is_answered_failed_and_the_run_exits_zero(self) -> None:
        for code in ("VolumeLimitExceeded", "InvalidParameterValue", "UnsupportedOperation"):
            with self.subTest(code=code):
                self.aws.rules.clear()
                before = len(self.answers())
                self.aws.fail("CreateVolume", code, message=f"{code} here")
                result = self.volume_run("create", event_id=320, data=self.data(size="10Gi"))
                self.assertExit(result)
                self.assertNoSecrets(result)
                answers = self.answers()[before:]
                self.assertEqual([a[0] for a in answers], ["failed"], answers)
                self.assertIn(code, answers[0][1]["message"])
                self.assertEqual(self.mine(), [])

    def test_a_transient_aws_error_exits_non_zero_and_answers_nothing(self) -> None:
        self.aws.fail("CreateVolume", "RequestLimitExceeded", status=503, message="slow down")
        result = self.volume_run("create", data=self.data(size="10Gi"), AWS_MAX_ATTEMPTS="1")
        self.assertNotEqual(result.code, 0, "the cluster must run the event again")
        self.assertNoSecrets(result)
        self.assertEqual(self.answers(), [])
        # control: once AWS answers, the redelivery completes
        self.aws.rules.clear()
        self.assertExit(self.volume_run("create", data=self.data(size="10Gi"), AWS_MAX_ATTEMPTS="1"))
        self.assertEqual([a[0] for a in self.answers()], ["ready"])


class SharedVolumes(VolumeCase):
    """A shared volume is an EFS access point; without ``EFS`` configured it is refused."""

    def setUp(self) -> None:
        super().setUp()
        efs = aws("efs")
        self.fs = efs.create_file_system(CreationToken="nca-test")["FileSystemId"]
        self.efs = efs

    def shared(self, **over: Any) -> dict[str, Any]:
        return self.data(type="shared", slot=None, zone=None, machine_id=None, instance_id=None, size=None, **over)

    def points(self) -> list[dict[str, Any]]:
        return [p for p in self.efs.describe_access_points(FileSystemId=self.fs)["AccessPoints"]
                if p.get("LifeCycleState") not in ("deleting", "deleted")]

    def test_create_makes_an_access_point_answers_ready_with_the_nfs_path_and_is_repeatable(self) -> None:
        result = self.volume_run("create", data=self.shared(), EFS=self.fs)
        self.assertExit(result)
        self.assertNoSecrets(result)
        (point,) = self.points()
        self.assertEqual(point["RootDirectory"]["Path"], "/nca/db/data")
        tags = {t["Key"]: t["Value"] for t in point.get("Tags", [])}
        self.assertEqual((tags.get("nca-cluster"), tags.get("nca-volume")), (self.fake.cluster_id, VOLUME))
        self.assertEqual(self.answers(), [("ready", {
            "external_id": point["AccessPointId"],
            "nfs": f"{self.fs}.efs.{REGION}.amazonaws.com:/nca/db/data", "device": None})])
        again = self.volume_run("create", data=self.shared(), EFS=self.fs)
        self.assertExit(again)
        self.assertEqual(len(self.points()), 1, "a second access point")
        self.assertEqual(self.aws.count("CreateAccessPoint"), 1)
        self.assertEqual(self.answers()[1], self.answers()[0])
        self.assertEqual(self.mine(), [], "a shared volume must not create an EBS disk")

    def test_delete_removes_the_access_point_and_answers_deleted_and_is_repeatable(self) -> None:
        self.assertExit(self.volume_run("create", data=self.shared(), EFS=self.fs))
        (point,) = self.points()
        data = self.shared(external_id=point["AccessPointId"])
        result = self.volume_run("delete", event_id=302, data=data, EFS=self.fs)
        self.assertExit(result)
        self.assertEqual(self.points(), [])
        self.assertEqual([a[0] for a in self.answers()][-1], "deleted")
        again = self.volume_run("delete", event_id=302, data=data, EFS=self.fs)
        self.assertExit(again)
        self.assertEqual([a[0] for a in self.answers()][-2:], ["deleted", "deleted"])

    def test_without_an_efs_file_system_a_shared_volume_is_answered_failed(self) -> None:
        result = self.volume_run("create", data=self.shared())
        self.assertExit(result)
        answers = self.answers()
        self.assertEqual([a[0] for a in answers], ["failed"])
        self.assertIn("EFS", answers[0][1]["message"])
        self.assertEqual(self.points(), [])

    def test_attach_detach_and_resize_of_a_shared_volume_only_answer(self) -> None:
        point = "fsap-0123456789abcdef0"
        data = self.shared(external_id=point)
        for verb, answer in (("attach", "ready"), ("detach", "detached"), ("resize", "resized")):
            with self.subTest(verb):
                before = len(self.answers())
                result = self.volume_run(verb, event_id=330, data=data, EFS=self.fs)
                self.assertExit(result)
                self.assertEqual([a[0] for a in self.answers()[before:]], [answer])
        self.assertEqual(self.aws.count("AttachVolume") + self.aws.count("DetachVolume")
                         + self.aws.count("ModifyVolume"), 0)

    def test_a_permanent_efs_error_is_answered_failed_and_a_transient_one_exits_non_zero(self) -> None:
        self.aws.fail("CreateAccessPoint", "FileSystemNotFound", status=404, message="no such file system")
        result = self.volume_run("create", data=self.shared(), EFS=self.fs)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertEqual([a[0] for a in self.answers()], ["failed"])
        self.aws.rules.clear()
        self.aws.fail("CreateAccessPoint", "ThrottlingException", status=429, message="slow down")
        before = len(self.answers())
        result = self.volume_run("create", event_id=302, data=self.shared(), EFS=self.fs, AWS_MAX_ATTEMPTS="1")
        self.assertNotEqual(result.code, 0)
        self.assertNoSecrets(result)
        self.assertEqual(len(self.answers()), before)


if __name__ == "__main__":
    unittest.main()
