"""COR-326, ``volume.*``: the calls the handler makes for each of the six event kinds, their arguments
and their order, and what a redelivery, a lost reply and a restart in the middle do. Against moto
(EC2 and EFS) and the SDK's fake cluster. NOT verified against a real AWS account.

The record: create (gp3, size in whole GiB rounded up, zone, ClientToken, tags nca-volume and nca-app,
waits available, attaches, then ready), shared (ready with the EFS nfs path), attach, detach (Force
from the event, then detached), resize (ModifyVolume then resized), delete (then deleted), treating
already attached, detached or deleted as success. Every run is compared with its row of the call table
(``Expect``): the exact AWS calls that change something, the exact cluster answers, nothing outside the
allowed table.
"""

from __future__ import annotations

import sys
import unittest
from dataclasses import dataclass
from typing import Any, Callable

from .harness import REGION, aws

from support import Drop  # noqa: E402  (importable once the harness has put the SDK's tests on the path)

from .cor326_support import Expect, VolumeCase326, lookup_filter  # noqa: E402

READY = "POST /v2/volumes/{id}:ready"
DETACHED = "POST /v2/volumes/{id}:detached"
RESIZED = "POST /v2/volumes/{id}:resized"
DELETED = "POST /v2/volumes/{id}:deleted"
FAILED = "POST /v2/volumes/{id}:failed"
DESCRIBE = {"DescribeVolumes"}
WITH_MODS = DESCRIBE | {"DescribeVolumesModifications"}

CREATE = Expect(["CreateVolume", "AttachVolume"], [READY], DESCRIBE)
ATTACH = Expect(["AttachVolume"], [READY], DESCRIBE)
DETACH = Expect(["DetachVolume"], [DETACHED], DESCRIBE)
RESIZE = Expect(["ModifyVolume"], [RESIZED], WITH_MODS)
DELETE_ATTACHED = Expect(["DetachVolume", "DeleteVolume"], [DELETED], DESCRIBE)
DELETE_DETACHED = Expect(["DeleteVolume"], [DELETED], DESCRIBE)
AWS_WRITES = ("CreateVolume", "AttachVolume", "DetachVolume", "ModifyVolume", "DeleteVolume")


def vid(n: int) -> str:
    return f"v-{n:016x}"


class Arguments(VolumeCase326):
    """The arguments and the order of the calls of each event kind."""

    def test_the_sizes_round_up_to_whole_gibibytes_the_record_names_50gi_and_1500mi(self) -> None:
        rows = [("50Gi", 50), ("1500Mi", 2), ("1025Mi", 2), ("1Gi", 1), ("100Mi", 1), ("1Ti", 1024)]
        for n, (size, gib) in enumerate(rows):
            with self.subTest(size=size):
                result = self.volume_run("create", event_id=500 + n, data=self.data(volume_id=vid(n), size=size),
                                         expect=CREATE, label=f"create {size}")
                self.assertExit(result)
                self.assertNoSecrets(result)
                (call,) = self.aws.of("CreateVolume")
                self.assertEqual((call.params["Size"], call.params["VolumeType"]), (str(gib), "gp3"))
                (volume,) = [v for v in self.mine() if self.tags_of(v)["nca-volume"] == vid(n)]
                self.assertEqual((volume["Size"], volume["VolumeType"]), (gib, "gp3"))

    def test_create_makes_the_volume_in_the_events_zone_with_the_record_tags_attaches_it_and_answers_ready(self) -> None:
        for n, zone in enumerate(("us-east-1a", "us-east-1b")):
            with self.subTest(zone=zone):
                instance = self.instances_by_zone[zone]
                data = self.data(volume_id=vid(n), size="10Gi", zone=zone, instance_id=instance)
                result = self.volume_run("create", event_id=510 + n, data=data, expect=CREATE, label=f"create in {zone}")
                self.assertExit(result)
                (call,) = self.aws.of("CreateVolume")
                self.assertEqual(call.params["AvailabilityZone"], zone)
                tags = self.tag_map(call.params)
                self.assertEqual((tags["nca-volume"], tags["nca-app"]), (vid(n), "db"), tags)
                self.assertEqual((tags["nca-name"], tags["nca-cluster"]), ("data", self.fake.cluster_id), tags)
                (volume,) = [v for v in self.mine() if self.tags_of(v)["nca-volume"] == vid(n)]
                self.assertEqual(volume["AvailabilityZone"], zone)
                self.assertEqual(self.attached_to(volume["VolumeId"]), [instance])
                # attaches after the volume is available, waits for in-use, and only then answers
                self.order("CreateVolume", "DescribeVolumes", "AttachVolume", "DescribeVolumes", READY)
                (attach,) = self.aws.of("AttachVolume")
                self.assertEqual((attach.params["VolumeId"], attach.params["InstanceId"], attach.params["Device"]),
                                 (volume["VolumeId"], instance, "/dev/sdf"))
                self.assertEqual(self.answers(),
                                 [("ready", {"external_id": volume["VolumeId"], "nfs": None, "device": None})])

    def test_create_does_not_attach_a_volume_that_is_still_creating(self) -> None:
        # the first look at the new volume reads "creating" (EC2 takes a while): AttachVolume may only
        # follow a look that read "available"
        self.aws.rewrite("DescribeVolumes", b"<status>available</status>", b"<status>creating</status>", times=1,
                         when=lambda p: not lookup_filter(p) and "VolumeId.1" in p)
        self.assertExit(self.volume_run("create", data=self.data(size="10Gi"), expect=CREATE, label="create, slow volume"))
        log = self.merged()
        (slow,) = [i for i, c in enumerate(log) if c.rewritten]
        attach = next(i for i, c in enumerate(log) if c.name == "AttachVolume")
        created = next(i for i, c in enumerate(log) if c.name == "CreateVolume")
        self.assertLess(created, slow)
        later = [c for c in log[slow + 1:attach] if c.name == "DescribeVolumes"]
        self.assertTrue(later, "AttachVolume was sent right after a look that read 'creating'")
        self.assertEqual(len(self.mine()), 1)

    def test_attach_attaches_to_the_events_instance_with_the_plans_device_then_answers_ready(self) -> None:
        ebs = self.make_volume()
        data = self.data(external_id=ebs)
        self.assertExit(self.volume_run("attach", data=data, expect=ATTACH))
        (attach,) = self.aws.of("AttachVolume")
        self.assertEqual((attach.params["VolumeId"], attach.params["InstanceId"], attach.params["Device"]),
                         (ebs, self.instance, "/dev/sdf"))
        self.order("AttachVolume", "DescribeVolumes", READY)
        self.assertEqual(self.answers(), [("ready", {"external_id": ebs, "nfs": None, "device": None})])
        self.assertEqual(self.attached_to(ebs), [self.instance])

    def test_detach_passes_force_from_the_event_then_answers_detached_once_the_volume_is_available(self) -> None:
        for n, force in enumerate((False, True)):
            with self.subTest(force=force):
                ebs = self.make_volume(volume=vid(n), attach=True)
                data = self.data(volume_id=vid(n), external_id=ebs, force=force)
                self.assertExit(self.volume_run("detach", event_id=520 + n, data=data, expect=DETACH))
                (detach,) = self.aws.of("DetachVolume")
                self.assertEqual((detach.params["VolumeId"], detach.params["InstanceId"], detach.params["Force"]),
                                 (ebs, self.instance, "true" if force else "false"))
                self.order("DetachVolume", "DescribeVolumes", DETACHED)
                self.assertEqual(self.attached_to(ebs), [])
                self.assertEqual(self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]["State"], "available")

    def test_resize_modifies_the_volume_to_the_rounded_size_then_answers_resized(self) -> None:
        for n, (before, size, gib) in enumerate([(10, "50Gi", 50), (1, "1500Mi", 2)]):
            with self.subTest(size=size):
                ebs = self.make_volume(size=before, attach=True, volume=vid(n))
                data = self.data(volume_id=vid(n), external_id=ebs, size=size)
                self.assertExit(self.volume_run("resize", event_id=530 + n, data=data, expect=RESIZE))
                (modify,) = self.aws.of("ModifyVolume")
                self.assertEqual((modify.params["VolumeId"], modify.params["Size"]), (ebs, str(gib)))
                self.order("ModifyVolume", RESIZED)
                self.assertEqual(self.size_of(ebs), gib)
        # a volume already of the size asked for is not modified, and the event is still answered
        ebs = self.make_volume(size=20, attach=True, volume=vid(9))
        self.assertExit(self.volume_run("resize", event_id=539, expect=Expect([], [RESIZED], WITH_MODS),
                                        data=self.data(volume_id=vid(9), external_id=ebs, size="20Gi")))

    def test_delete_of_a_volume_that_is_still_attached_detaches_it_first_then_deletes_then_answers(self) -> None:
        ebs = self.make_volume(attach=True)
        self.assertExit(self.volume_run("delete", data=self.data(external_id=ebs), expect=DELETE_ATTACHED,
                                        label="delete an attached volume"))
        self.order("DetachVolume", "DeleteVolume", DELETED)
        (detach,) = self.aws.of("DetachVolume")
        self.assertEqual((detach.params["VolumeId"], detach.params["Force"]), (ebs, "true"))
        self.assertEqual([v["VolumeId"] for v in self.mine()], [])
        self.assertEqual([a[0] for a in self.answers()], ["deleted"])
        # a volume that is not attached is deleted without a detach
        other = self.make_volume(volume=vid(1))
        self.assertExit(self.volume_run("delete", event_id=541, data=self.data(volume_id=vid(1), external_id=other),
                                        expect=DELETE_DETACHED, label="delete a detached volume"))
        self.assertEqual(self.aws.count("DetachVolume"), 0)

    def test_a_permanent_aws_refusal_is_answered_failed_with_the_aws_code(self) -> None:
        self.aws.fail("CreateVolume", "VolumeLimitExceeded", message="you have reached the volume limit")
        result = self.volume_run("create", data=self.data(size="10Gi"),
                                 expect=Expect(["CreateVolume"], [FAILED], DESCRIBE), label="create refused for good")
        self.assertExit(result)
        ((verb, body),) = self.answers()
        self.assertEqual(verb, "failed")
        self.assertIn("VolumeLimitExceeded", body["message"])
        self.assertEqual(self.mine(), [])


@dataclass
class Scenario:
    """One verb of a persistent volume: its event, its two rows of the call table (the delivery that
    does the work, and a redelivery after it), the answer and a check of the end state."""

    verb: str
    data: dict[str, Any]
    first: Expect
    again: Expect
    answer: str
    lose: str  # the AWS call whose reply a test loses
    done: Callable[[], None]


class ScenarioCase(VolumeCase326):
    VERBS = ("create", "attach", "detach", "resize", "delete")

    def scenario(self, verb: str, salt: int = 0) -> Scenario:
        """The set-up of ``verb`` in moto (a volume of its own: ``salt`` makes the ids unique) and its rows."""
        volume = vid(salt * 10 + self.VERBS.index(verb) + 1)
        if verb == "create":
            return Scenario("create", self.data(volume_id=volume, size="10Gi"), CREATE, Expect([], [READY], DESCRIBE),
                            "ready", "CreateVolume", lambda: self._created(volume))
        if verb == "attach":
            ebs = self.make_volume(volume=volume)
            return Scenario("attach", self.data(volume_id=volume, external_id=ebs), ATTACH, Expect([], [READY], DESCRIBE),
                            "ready", "AttachVolume", lambda: self.assertEqual(self.attached_to(ebs), [self.instance]))
        if verb == "detach":
            ebs = self.make_volume(volume=volume, attach=True)
            return Scenario("detach", self.data(volume_id=volume, external_id=ebs, force=False), DETACH,
                            Expect([], [DETACHED], DESCRIBE), "detached", "DetachVolume",
                            lambda: self.assertEqual(self.attached_to(ebs), []))
        if verb == "resize":
            ebs = self.make_volume(volume=volume, size=10, attach=True)
            return Scenario("resize", self.data(volume_id=volume, external_id=ebs, size="20Gi"), RESIZE,
                            Expect([], [RESIZED], WITH_MODS), "resized", "ModifyVolume",
                            lambda: self.assertEqual(self.size_of(ebs), 20))
        ebs = self.make_volume(volume=volume, attach=True)
        return Scenario("delete", self.data(volume_id=volume, external_id=ebs), DELETE_ATTACHED,
                        Expect(["DeleteVolume"], [DELETED], DESCRIBE), "deleted", "DeleteVolume",
                        lambda: self.assertNotIn(ebs, [v["VolumeId"] for v in self.ec2.describe_volumes()["Volumes"]]))

    def _created(self, volume: str) -> None:
        found = [v for v in self.mine() if self.tags_of(v)["nca-volume"] == volume]
        self.assertEqual(len(found), 1, f"volumes of {volume}: {found}")
        self.assertEqual(self.attached_to(found[0]["VolumeId"]), [self.instance])


class Redelivery(ScenarioCase):
    def test_each_verb_delivered_twice_changes_nothing_the_second_time_and_answers_both_times(self) -> None:
        for verb in self.VERBS:
            with self.subTest(verb):
                s = self.scenario(verb)
                self.assertExit(self.volume_run(verb, data=s.data, expect=s.first, label=f"{verb}: first delivery"))
                first = self.answers()
                s.done()
                self.assertExit(self.volume_run(verb, data=s.data, expect=s.again, label=f"{verb}: redelivery"))
                self.assertEqual([a[0] for a in self.answers()], [s.answer])
                self.assertEqual(self.answers(), first, "the redelivery answers the cluster again, the same way")
                s.done()

    def test_an_attach_of_an_attached_volume_and_a_detach_of_a_detached_one_succeed_without_a_call(self) -> None:
        attached = self.make_volume(volume=vid(20), attach=True)
        self.assertExit(self.volume_run("attach", data=self.data(volume_id=vid(20), external_id=attached),
                                        expect=Expect([], [READY], DESCRIBE), label="attach, already attached"))
        self.assertEqual(self.attached_to(attached), [self.instance])
        free = self.make_volume(volume=vid(21))
        self.assertExit(self.volume_run("detach", event_id=302, data=self.data(volume_id=vid(21), external_id=free, force=False),
                                        expect=Expect([], [DETACHED], DESCRIBE), label="detach, already detached"))
        self.assertEqual(self.attached_to(free), [])
        # a delete of a volume that is already gone
        gone = self.make_volume(volume=vid(22))
        self.ec2.delete_volume(VolumeId=gone)
        self.assertExit(self.volume_run("delete", event_id=303, data=self.data(volume_id=vid(22), external_id=gone),
                                        expect=Expect(["DeleteVolume"], [DELETED], DESCRIBE), label="delete, already deleted"))
        self.assertEqual([a[0] for a in self.answers()], ["deleted"])

    def test_a_lost_reply_of_the_aws_call_leaves_one_correct_end_state_after_at_most_one_redelivery(self) -> None:
        for verb in self.VERBS:
            with self.subTest(verb):
                s = self.scenario(verb)
                self.aws.lose_reply(s.lose, times=1)
                answers: list[tuple[str, dict[str, Any]]] = []
                exit_codes: list[int] = []
                for run in (1, 2):
                    result = self.volume_run(verb, data=s.data, label=f"{verb}: lost AWS reply of {s.lose}, run {run}")
                    exit_codes.append(result.code)
                    answers += self.answers()
                    if result.code == 0:
                        break
                sys.stderr.write(f"COR326 lost AWS reply of {s.lose} for volume.{verb}: exit codes {exit_codes}\n")
                self.assertEqual(exit_codes[-1], 0, f"{verb}: still failing after a redelivery: {exit_codes}")
                self.assertIn(s.answer, [a[0] for a in answers], f"{verb} never answered the cluster")
                s.done()

    def test_a_lost_answer_is_resent_by_the_sdk_with_the_same_idempotency_key_and_nothing_is_repeated_in_aws(self) -> None:
        for verb in self.VERBS:
            with self.subTest(verb):
                s = self.scenario(verb)
                self.fake.on("POST", f"/v2/volumes/{s.data['volume_id']}:{s.answer}", Drop(), lambda request: {"applied": True})
                answer = f"POST /v2/volumes/{{id}}:{s.answer}"
                result = self.volume_run(verb, data=s.data, expect=Expect(s.first.writes, [answer, answer], s.first.reads),
                                         label=f"{verb}: first answer lost")
                self.assertExit(result)
                keys = {c.headers.get("idempotency-key") for c in self.merged() if c.name == answer}
                self.assertEqual(len(keys), 1, f"the two answers carry different Idempotency-Keys: {keys}")
                self.assertTrue(keys.pop())
                s.done()

    def test_an_answer_lost_until_the_sdk_gives_up_is_redelivered_and_the_second_run_only_answers(self) -> None:
        for verb in self.VERBS:
            with self.subTest(verb):
                s = self.scenario(verb)
                route = f"/v2/volumes/{s.data['volume_id']}:{s.answer}"
                self.fake.on("POST", route, Drop())  # every attempt is lost
                failed = self.volume_run(verb, data=s.data, label=f"{verb}: the answer never arrives")
                self.assertNotEqual(failed.code, 0, "the run must fail so that the cluster runs the event again")
                self.assertNoSecrets(failed)
                self.assertGreaterEqual(len([c for c in self.merged() if c.name.endswith(f":{s.answer}")]), 2)
                self.assertEqual([c.name for c in self.merged() if c.side == "aws" and c.name in AWS_WRITES],
                                 s.first.writes)
                s.done()
                self.fake.on("POST", route, lambda request: {"applied": True})
                self.assertExit(self.volume_run(verb, data=s.data, expect=s.again, label=f"{verb}: redelivery"))
                s.done()


class Restart(ScenarioCase):
    """The handler process dies in the middle (SIGKILL when an AWS call has been executed and its reply
    is lost); the cluster runs the same event again."""

    def test_a_kill_after_any_aws_call_is_finished_by_the_redelivery_with_one_volume_and_one_answer(self) -> None:
        cases = [
            ("create", "CreateVolume"), ("create", "AttachVolume"), ("attach", "AttachVolume"),
            ("detach", "DetachVolume"), ("resize", "ModifyVolume"), ("delete", "DetachVolume"), ("delete", "DeleteVolume"),
        ]
        for n, (verb, kill_on) in enumerate(cases):
            with self.subTest(verb=verb, killed_after=kill_on):
                s = self.scenario(verb, salt=n + 1)
                self.aws.kill_rules.clear()
                self.forget_calls()
                killed = self.run_killed(self.event(f"volume.{verb}", s.data, event_id=600 + n, app_id="db"), kill_on=kill_on)
                self.assertNotEqual(killed.code, 0, "the run was killed")
                self.assertEqual(self.answers(), [], "a killed run answered the cluster")
                self.assertExit(self.volume_run(verb, event_id=600 + n, data=s.data, label=f"{verb}: redelivery after a kill"))
                self.assertEqual([a[0] for a in self.answers()], [s.answer])
                s.done()


class Shared(VolumeCase326):
    """A shared volume is an EFS access point; its rows of the call table."""

    def setUp(self) -> None:
        super().setUp()
        efs = aws("efs")
        self.fs = efs.create_file_system(CreationToken="nca-cor326")["FileSystemId"]
        self.efs = efs

    def shared(self, **over: Any) -> dict[str, Any]:
        return self.data(type="shared", slot=None, zone=None, machine_id=None, instance_id=None, size=None, **over)

    def points(self) -> list[dict[str, Any]]:
        return [p for p in self.efs.describe_access_points(FileSystemId=self.fs)["AccessPoints"]
                if p.get("LifeCycleState") not in ("deleting", "deleted")]

    def test_the_event_kinds_of_a_shared_volume_make_the_documented_calls(self) -> None:
        look = {"DescribeAccessPoints"}
        result = self.volume_run("create", data=self.shared(), expect=Expect(["CreateAccessPoint"], [READY], look),
                                 EFS=self.fs, label="shared create")
        self.assertExit(result)
        (point,) = self.points()
        self.assertEqual(point["RootDirectory"]["Path"], "/nca/db/data")
        nfs = f"{self.fs}.efs.{REGION}.amazonaws.com:/nca/db/data"
        self.assertEqual(self.answers(), [("ready", {"external_id": point["AccessPointId"], "nfs": nfs, "device": None})])
        # redelivered: found by its tag, nothing created
        self.assertExit(self.volume_run("create", data=self.shared(), expect=Expect([], [READY], look), EFS=self.fs,
                                        label="shared create, redelivered"))
        self.assertEqual(len(self.points()), 1)
        data = self.shared(external_id=point["AccessPointId"])
        for n, (verb, cluster, answer) in enumerate([("attach", READY, "ready"), ("detach", DETACHED, "detached"),
                                                      ("resize", RESIZED, "resized")]):
            self.assertExit(self.volume_run(verb, event_id=310 + n, data=data, expect=Expect([], [cluster], set()),
                                            EFS=self.fs, label=f"shared {verb}"))
            self.assertEqual([a[0] for a in self.answers()], [answer])
        self.assertExit(self.volume_run("delete", event_id=320, data=data,
                                        expect=Expect(["DeleteAccessPoint"], [DELETED], set()), EFS=self.fs,
                                        label="shared delete"))
        self.assertEqual(self.points(), [])
        self.assertExit(self.volume_run("delete", event_id=320, data=data,
                                        expect=Expect(["DeleteAccessPoint"], [DELETED], set()), EFS=self.fs,
                                        label="shared delete, redelivered"))

    def test_a_shared_volume_without_a_file_system_is_answered_failed_without_a_call(self) -> None:
        result = self.volume_run("create", data=self.shared(), expect=Expect([], [FAILED], set()), label="shared, no EFS")
        self.assertExit(result)
        self.assertIn("EFS", self.answers()[0][1]["message"])


if __name__ == "__main__":
    unittest.main()
