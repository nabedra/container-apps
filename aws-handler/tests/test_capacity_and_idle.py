"""The AWS handler's ``capacity.needed`` and ``machine.idle`` runs, against moto (a fake EC2 API)
and the SDK's fake cluster. NOT verified against a real AWS account.

Each test runs ``aws_handler.py`` as a process with one event, the way the cluster runs it.
Records: FT-305 (a run is repeated, so every step must be idempotent), SEC-302 (no key, token or
bootstrap script in the output), and the reference handler of v2.md section 15.
"""

from __future__ import annotations

import unittest
from typing import Any

from .harness import HandlerCase

CAPACITY = "capacity.needed"
IDLE = "machine.idle"
TYPES = "m5.xlarge,m6g.xlarge"


def shortage(**over: Any) -> dict[str, Any]:
    """A ``capacity.needed`` payload: 7 cores and 20 GiB wanted, the largest pod 3 cores / 2 GiB."""
    data = {
        "shortage_id": "sh-7", "pending_since": 1765275000000, "pending_pods": 4,
        "requested": {"cpu": 7.0, "memory": "20Gi", "disk": "40Gi"},
        "largest_pod": {"cpu": 3.0, "memory": "2Gi", "disk": "1Gi"},
        "architectures": ["amd64"], "preferred_zone": "us-east-1b", "required_zone": None,
        "joining": 0, "machines": 2,
    }
    data.update(over)
    return data


class CapacityNeeded(HandlerCase):
    def setUp(self) -> None:
        super().setUp()
        self.zones = self.network()
        self.config = {
            "INSTANCE_TYPES": TYPES, "SUBNETS": ",".join(self.zones.values()),
            "LAUNCH_TEMPLATE": self.launch_template(), "MAX_MACHINES": "10",
        }

    def launch(self, data: dict[str, Any] | None = None, *, event_id: int = 101, **env: str) -> Any:
        event = self.event(CAPACITY, shortage(**(data or {})), event_id=event_id)
        return self.run_handler(event, **{**self.config, **env})

    def test_launches_the_right_instances_with_the_invite_as_user_data(self) -> None:
        """Count, type, zone, user data and tags (the control of the architecture test below:
        amd64 gets the amd64 type of the same list)."""
        result = self.launch()
        self.assertExit(result)
        self.assertNoSecrets(result)
        found = self.instances()
        # 7 cores wanted / 3.75 per m5.xlarge = 2; 20 GiB / 13.9 GiB = 2: two instances.
        self.assertEqual(len(found), 2, result.err)
        self.assertEqual({i["InstanceType"] for i in found}, {"m5.xlarge"})
        # the subnet of the preferred zone
        self.assertEqual({i["SubnetId"] for i in found}, {self.zones["us-east-1b"]})
        self.assertEqual({i["Placement"]["AvailabilityZone"] for i in found}, {"us-east-1b"})
        # one invite for all of them, sized to the count, labelled
        invites = self.api.requests("POST", r"/v2/machines:invite")
        self.assertEqual(len(invites), 1)
        body = invites[0].json()
        self.assertEqual((body["role"], body["max_uses"]), ("worker", 2))
        self.assertEqual(body["labels"], {"nca-launched-by": "aws-handler"})
        self.assertEqual(len(self.api.requests("POST", r"/v2/tokens/[^/]+:confirm")), 1)
        self.assertEqual(invites[0].headers["authorization"], "Bearer " + self.fake.api_key.text)
        bootstrap = self.api.invites[0]["bootstrap"]
        for instance in found:
            self.assertEqual(self.user_data(instance["InstanceId"]), bootstrap)
            tags = self.tags_of(instance)
            self.assertEqual(tags.get("nca-cluster"), self.fake.cluster_id)
            self.assertEqual(tags.get("nca-event"), "101")
            self.assertEqual(tags.get("nca-shortage"), "sh-7")

    def test_an_arm64_only_shortage_gets_the_arm64_type(self) -> None:
        result = self.launch({"architectures": ["arm64"]})
        self.assertExit(result)
        self.assertEqual({i["InstanceType"] for i in self.instances()}, {"m6g.xlarge"}, result.err)

    def test_a_required_zone_picks_its_subnet_and_one_without_a_subnet_launches_nothing(self) -> None:
        self.assertExit(self.launch({"required_zone": "us-east-1a", "preferred_zone": None}))
        self.assertEqual({i["SubnetId"] for i in self.instances()}, {self.zones["us-east-1a"]})
        # a zone the configured subnets do not cover: nothing is launched, no invite is issued
        invites = len(self.api.requests("POST", r"/v2/machines:invite"))
        result = self.launch({"required_zone": "eu-west-1a"}, event_id=102)
        self.assertExit(result)
        self.assertEqual(len(self.instances()), 2)
        self.assertEqual(len(self.api.requests("POST", r"/v2/machines:invite")), invites)

    def test_the_same_event_again_creates_nothing_and_asks_for_no_second_invite(self) -> None:
        first = self.launch()
        self.assertExit(first)
        before = {i["InstanceId"] for i in self.instances()}
        self.assertEqual(len(before), 2)
        again = self.launch()
        self.assertExit(again)
        self.assertNoSecrets(again)
        self.assertEqual({i["InstanceId"] for i in self.instances()}, before, "the redelivery launched")
        self.assertEqual(len(self.api.requests("POST", r"/v2/machines:invite")), 1, "a second invite")
        self.assertEqual(self.aws.count("RunInstances"), 1)
        # control: another event (another shortage episode, or a later repeat) launches again
        self.assertExit(self.launch(event_id=102))
        self.assertEqual(len(self.instances()), 4)
        self.assertEqual(len(self.api.requests("POST", r"/v2/machines:invite")), 2)

    def test_machines_that_are_still_joining_launch_nothing(self) -> None:
        result = self.launch({"joining": 2})
        self.assertExit(result)
        self.assertEqual(self.instances(), [])
        self.assertEqual(self.api.requests("POST", r"/v2/machines:invite"), [])
        self.assertEqual(self.aws.count("RunInstances"), 0)
        # control: the same event with nothing joining launches
        self.assertExit(self.launch({"joining": 0}))
        self.assertEqual(len(self.instances()), 2)

    def test_the_limits_hold_max_machines_and_a_pod_no_configured_type_fits(self) -> None:
        # 9 workers already, MAX 10: room for one, though two were asked for
        self.assertExit(self.launch({"machines": 9}))
        self.assertEqual(len(self.instances()), 1)
        # already at the maximum
        self.assertExit(self.launch({"machines": 10}, event_id=102))
        self.assertEqual(len(self.instances()), 1)
        # a pod larger than any configured type
        before = len(self.api.requests("POST", r"/v2/machines:invite"))
        self.assertExit(self.launch({"largest_pod": {"cpu": 64.0, "memory": "2Gi", "disk": "0"}}, event_id=103))
        self.assertEqual(len(self.instances()), 1)
        self.assertEqual(len(self.api.requests("POST", r"/v2/machines:invite")), before)

    def test_a_transient_aws_error_exits_non_zero_and_prints_no_secret(self) -> None:
        self.aws.fail("RunInstances", "RequestLimitExceeded", status=503, message="slow down")
        result = self.launch(AWS_MAX_ATTEMPTS="1")
        self.assertNotEqual(result.code, 0, "the cluster must run the event again")
        self.assertNoSecrets(result)
        self.assertEqual(self.instances(), [])
        # control: when the error is gone the redelivery launches (a fresh invite is fine)
        self.aws.rules.clear()
        self.assertExit(self.launch(AWS_MAX_ATTEMPTS="1"))
        self.assertEqual(len(self.instances()), 2)


class MachineIdle(HandlerCase):
    """``machine.idle`` terminates only what this handler launched."""

    def setUp(self) -> None:
        super().setUp()
        self.zones = self.network()
        self.template = self.launch_template()

    def launched(self) -> str:
        """An instance launched by the handler for a capacity event (so it carries its tags)."""
        before = {i["InstanceId"] for i in self.instances()}
        result = self.run_handler(
            self.event(CAPACITY, shortage(requested={"cpu": 3.0, "memory": "2Gi", "disk": "1Gi"}), event_id=50),
            INSTANCE_TYPES=TYPES, SUBNETS=",".join(self.zones.values()), LAUNCH_TEMPLATE=self.template)
        self.assertExit(result)
        new = [i for i in self.instances() if i["InstanceId"] not in before]
        self.assertEqual(len(new), 1, result.err)
        return new[0]["InstanceId"]

    def foreign(self, tags: list[dict[str, str]]) -> str:
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        spec: dict[str, Any] = {"ImageId": ami, "MinCount": 1, "MaxCount": 1}
        if tags:
            spec["TagSpecifications"] = [{"ResourceType": "instance", "Tags": tags}]
        return self.ec2.run_instances(**spec)["Instances"][0]["InstanceId"]

    def idle(self, instance: str, *, machines: int = 3, machine: str = "00000000000000b1",
             event_id: int = 200, **env: str) -> Any:
        data = {"machine_id": machine, "instance_id": instance, "instance_type": "m5.xlarge",
                "zone": "us-east-1b", "idle_since": 1765275000000, "pods": 0, "labels": {}, "machines": machines}
        return self.run_handler(self.event(IDLE, data, event_id=event_id, machine_id=machine), **env)

    def state_of(self, instance: str) -> str:
        return self.ec2.describe_instances(InstanceIds=[instance])["Reservations"][0]["Instances"][0]["State"]["Name"]

    def test_drains_terminates_and_removes_an_instance_it_launched(self) -> None:
        mine = self.launched()
        result = self.idle(mine)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))
        paths = self.api.paths()
        drain = [i for i, p in enumerate(paths) if p.endswith(":drain")]
        remove = [i for i, p in enumerate(paths) if p.startswith("DELETE /v2/machines/")]
        self.assertEqual((len(drain), len(remove)), (1, 1), paths)
        self.assertLess(drain[0], remove[0], "the machine is removed after it is drained")
        self.assertEqual(self.api.requests("POST", ":drain")[0].json(), {"timeout": 600000})
        self.assertEqual(self.api.requests("DELETE", r"/v2/machines/")[0].query, {})

    def test_an_instance_it_did_not_launch_is_left_alone(self) -> None:
        for what, tags in [
            ("no tags", []),
            ("another cluster's tag", [{"Key": "nca-cluster", "Value": "00000000-0000-0000-0000-000000000000"}]),
            ("an unrelated tag", [{"Key": "Name", "Value": "controller-1"}]),
        ]:
            with self.subTest(what):
                other = self.foreign(tags)
                result = self.idle(other)
                self.assertExit(result)
                self.assertEqual(self.state_of(other), "running", what)
                self.assertEqual(self.api.requests("POST", ":drain"), [], what)
                self.assertEqual(self.api.requests("DELETE", r"/v2/machines/"), [], what)
        # no instance named in the event at all
        self.assertExit(self.idle(""))
        self.assertEqual(self.api.requests("POST", ":drain"), [])
        # control: the one it launched is taken
        mine = self.launched()
        self.assertExit(self.idle(mine, event_id=201))
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))

    def test_the_minimum_is_kept(self) -> None:
        mine = self.launched()
        result = self.idle(mine, machines=3, MIN_MACHINES="3")
        self.assertExit(result)
        self.assertEqual(self.state_of(mine), "running")
        self.assertEqual(self.api.requests("POST", ":drain"), [])
        # control: one more than the minimum
        self.assertExit(self.idle(mine, machines=4, MIN_MACHINES="3", event_id=201))
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))

    def test_a_drain_the_cluster_undoes_keeps_the_instance(self) -> None:
        mine = self.launched()
        machine = "00000000000000b1"
        from .harness import ok
        self.fake.on("POST", f"/v2/machines/{machine}:drain", ok(
            {"machine_id": machine, "state": "failed", "message": "evacuation is unsafe: 1 pod has no other room"}))
        result = self.idle(mine, machine=machine)
        self.assertExit(result)
        self.assertEqual(self.state_of(mine), "running", "a machine whose drain failed must keep its host")
        self.assertEqual(self.api.requests("DELETE", r"/v2/machines/"), [])

    def test_the_run_can_be_repeated_after_it_finished(self) -> None:
        mine = self.launched()
        self.assertExit(self.idle(mine))
        # the redelivery: the machine is gone (drain: 404), the instance already terminating
        from .harness import api_error
        self.fake.on("POST", "/v2/machines/00000000000000b1:drain", api_error(404, "not_found", "no machine"))
        again = self.idle(mine)
        self.assertExit(again)
        self.assertNoSecrets(again)
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))


if __name__ == "__main__":
    unittest.main()
