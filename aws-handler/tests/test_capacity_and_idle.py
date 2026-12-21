"""The AWS handler's ``capacity.needed`` and ``machine.idle`` runs, against moto (a fake EC2 API)
and a stub cluster that speaks admin API v3. NOT verified against a real AWS account.

Each test runs ``aws_handler.py`` as a process with one event, the way the cluster runs it.
Records: FT-305 (a run is repeated, so every step must be idempotent), SEC-302 (no key, token or
bootstrap script in the output), and VMS-002 (the handler holds no machine bounds: it follows the
``reason``, ``room`` and ``needed`` of each event).

The stub cluster of this file (``V3Api``) answers ``GET /v3/info`` and the few calls the handler
makes under ``/v3``. The shared harness (``harness.py``) still has the retired ``/v2`` stub; this
file does not use it, and no other test file is changed.
"""

from __future__ import annotations

import re
import unittest
from typing import Any

from .harness import AwsFaults, FakeApi, HandlerCase, api_error, aws as aws_client, moto_url, ok, reset_moto

# The SDK is importable once the harness has imported the fake cluster's ``support`` package.
from nabedra_container_apps import aws as sdk_aws  # noqa: E402

CAPACITY = "capacity.needed"
IDLE = "machine.idle"
TYPES = "m5.xlarge,m6g.xlarge"
# VMS-002: the first type is not the smallest one, so a floor event that took the smallest
# fitting type (as a pending event does) would be seen.
FIRST_TYPE_FIRST = "m5.2xlarge,m5.xlarge"
ZERO = {"cpu": 0.0, "memory": "0", "disk": "0"}
MACHINE = "00000000000000b1"


def shortage(**over: Any) -> dict[str, Any]:
    """A ``capacity.needed`` payload of a pending request: 7 cores and 20 GiB wanted, the largest
    pod 3 cores / 2 GiB, no machine scale (``room`` null)."""
    data = {
        "shortage_id": "sh-7", "reason": "pending", "room": None, "needed": None,
        "pending_since": 1765275000000, "pending_pods": 4,
        "requested": {"cpu": 7.0, "memory": "20Gi", "disk": "40Gi"},
        "largest_pod": {"cpu": 3.0, "memory": "2Gi", "disk": "1Gi"},
        "architectures": ["amd64"], "preferred_zone": "us-east-1b", "required_zone": None, "requires": {},
        "joining": 0, "machines": 2,
    }
    data.update(over)
    return data


def floor(*, needed: int, room: int | None, **over: Any) -> dict[str, Any]:
    """A floor event (``reason`` ``min``): no pending pod, zero request, no architecture."""
    return shortage(**{
        "reason": "min", "needed": needed, "room": room, "pending_pods": 0, "requested": dict(ZERO),
        "largest_pod": dict(ZERO), "architectures": [], "preferred_zone": None, "required_zone": None,
        "requires": {}, "joining": 0, "machines": 0, **over})


def pending(*, room: int | None, cpu: float, **over: Any) -> dict[str, Any]:
    """A pending event whose ``requested`` needs ``ceil(cpu / 3.75)`` machines of m5.xlarge
    (20 GiB needs two of them, so ``cpu`` of 8 to 11 needs three)."""
    return shortage(**{
        "reason": "pending", "needed": None, "room": room,
        "requested": {"cpu": cpu, "memory": "20Gi", "disk": "40Gi"}, "joining": 0, "machines": 0, **over})


def worker(machine_id: str, instance_id: str, state: str = "active") -> dict[str, Any]:
    """A worker as ``GET /v3/machines`` lists it."""
    quantity = {"cpu": 3.75, "memory": 15032385536, "disk": 96636764160}
    return {
        "id": machine_id, "address": "10.0.1.5:7400", "role": "worker", "raft_role": None, "ingress": False,
        "zone": "us-east-1b", "cloud": "aws", "instance_id": instance_id, "instance_type": "m5.xlarge",
        "labels": {}, "architecture": "amd64", "daemon_version": "1.2.3", "state": state, "idle_since": None,
        "last_seen": 1765275243000,
        "resources": {key: dict(quantity) for key in ("capacity", "allocatable", "allocated", "available")},
    }


class V3Api(FakeApi):
    """The cluster calls the handler makes, answered the way ``docs/api/v3.md`` answers them.
    ``machines`` is what ``GET /v3/machines`` lists."""

    def __init__(self) -> None:
        super().__init__()
        self.machines: list[dict[str, Any]] = []
        self.fake.on("GET", "/v3/info", ok({
            "api_version": 3, "cluster_id": self.fake.cluster_id, "cluster_name": "fake",
            "daemon_version": "1.2.3", "machine_id": "00000000000000a1", "scope": "infrastructure"}))
        self._routes = [
            ("GET", re.compile(r"/v3/machines"), lambda r: {"items": list(self.machines)}),
            ("POST", re.compile(r"/v3/machines:invite"), self._invite),
            ("POST", re.compile(r"/v3/tokens/([^/:]+):confirm"), lambda r, i: {"id": i, "active": True}),
            ("POST", re.compile(r"/v3/machines/([^/:]+):drain"), lambda r, m: {
                "machine_id": m, "state": "completed", "message": None, "reason": None}),
            ("DELETE", re.compile(r"/v3/machines/([^/:]+)"), lambda r, m: {"removed": True}),
        ]

    def requests(self, method: str | None = None, pattern: str | None = None) -> list[Any]:
        return [r for r in super().requests(method, pattern) if r.path != "/v3/info"]

    def paths(self) -> list[str]:
        return [p for p in super().paths() if p != "GET /v3/info"]


class V3Case(HandlerCase):
    """A fresh moto state and a fresh v3 stub cluster per test, and the helpers both handler
    suites below share. ``ENV`` is added to the environment of every handler run."""

    ENV: dict[str, str] = {}
    INSTANCE_TYPES = TYPES
    api: V3Api

    def setUp(self) -> None:
        # HandlerCase.setUp would start the retired /v2 stub; this starts the same pieces with the v3 one.
        unittest.TestCase.setUp(self)
        reset_moto()
        self.api = V3Api()
        self.addCleanup(self.api.stop)
        self.aws = AwsFaults(moto_url())
        self.addCleanup(self.aws.stop)
        self.ec2 = aws_client("ec2")
        self.zones = self.network()
        self.template = self.launch_template()
        self.config = {
            "INSTANCE_TYPES": self.INSTANCE_TYPES, "SUBNETS": ",".join(self.zones.values()),
            "LAUNCH_TEMPLATE": self.template,
        }

    def run_handler(self, event: str, **env: str) -> Any:
        return super().run_handler(event, **{**self.ENV, **env})

    def deliver(self, data: dict[str, Any], *, event_id: int, **env: str) -> Any:
        """One ``capacity.needed`` event; the handler's run must exit 0."""
        result = self.run_handler(self.event(CAPACITY, data, event_id=event_id), **{**self.config, **env})
        self.assertExit(result)
        self.assertNoSecrets(result)
        return result

    def launch(self, data: dict[str, Any] | None = None, *, event_id: int = 101, **env: str) -> Any:
        return self.run_handler(self.event(CAPACITY, shortage(**(data or {})), event_id=event_id),
                                **{**self.config, **env})

    def launched(self) -> str:
        """An instance launched by the handler for a capacity event (so it carries its tags)."""
        before = {i["InstanceId"] for i in self.instances()}
        result = self.run_handler(
            self.event(CAPACITY, shortage(requested={"cpu": 3.0, "memory": "2Gi", "disk": "1Gi"}), event_id=50),
            **self.config)
        self.assertExit(result)
        new = [i for i in self.instances() if i["InstanceId"] not in before]
        self.assertEqual(len(new), 1, result.err)
        return new[0]["InstanceId"]

    def idle(self, instance: str, *, machines: int = 3, machine: str = MACHINE,
             event_id: int = 200, **env: str) -> Any:
        data = {"machine_id": machine, "instance_id": instance, "instance_type": "m5.xlarge",
                "zone": "us-east-1b", "idle_since": 1765275000000, "pods": 0, "labels": {}, "machines": machines}
        return self.run_handler(self.event(IDLE, data, event_id=event_id, machine_id=machine), **env)

    def state_of(self, instance: str) -> str:
        return self.ec2.describe_instances(InstanceIds=[instance])["Reservations"][0]["Instances"][0]["State"]["Name"]


class CapacityNeeded(V3Case):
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
        invites = self.api.requests("POST", r"/v3/machines:invite")
        self.assertEqual(len(invites), 1)
        body = invites[0].json()
        self.assertEqual((body["role"], body["max_uses"]), ("worker", 2))
        self.assertEqual(body["labels"], {"nca-launched-by": "aws-handler"})
        self.assertEqual(len(self.api.requests("POST", r"/v3/tokens/[^/]+:confirm")), 1)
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
        invites = len(self.api.requests("POST", r"/v3/machines:invite"))
        result = self.launch({"required_zone": "eu-west-1a"}, event_id=102)
        self.assertExit(result)
        self.assertEqual(len(self.instances()), 2)
        self.assertEqual(len(self.api.requests("POST", r"/v3/machines:invite")), invites)

    def test_the_same_event_again_creates_nothing_and_asks_for_no_second_invite(self) -> None:
        first = self.launch()
        self.assertExit(first)
        before = {i["InstanceId"] for i in self.instances()}
        self.assertEqual(len(before), 2)
        again = self.launch()
        self.assertExit(again)
        self.assertNoSecrets(again)
        self.assertEqual({i["InstanceId"] for i in self.instances()}, before, "the redelivery launched")
        self.assertEqual(len(self.api.requests("POST", r"/v3/machines:invite")), 1, "a second invite")
        self.assertEqual(self.aws.count("RunInstances"), 1)
        # control: a new event with this handler's two launches not joined yet launches nothing
        # more; once they have joined, the same request launches again
        self.assertExit(self.launch(event_id=102))
        self.assertEqual(len(self.instances()), 2)
        self.api.machines = [worker("00000000000000c1", i["InstanceId"]) for i in self.instances()]
        self.assertExit(self.launch(event_id=103))
        self.assertEqual(len(self.instances()), 4)
        self.assertEqual(len(self.api.requests("POST", r"/v3/machines:invite")), 2)

    def test_machines_that_are_still_joining_launch_nothing(self) -> None:
        result = self.launch({"joining": 2})
        self.assertExit(result)
        self.assertEqual(self.instances(), [])
        self.assertEqual(self.api.requests("POST", r"/v3/machines:invite"), [])
        self.assertEqual(self.aws.count("RunInstances"), 0)
        # control: the same event with nothing joining launches
        self.assertExit(self.launch({"joining": 0}))
        self.assertEqual(len(self.instances()), 2)

    def test_a_pod_no_configured_type_fits_launches_nothing(self) -> None:
        result = self.launch({"largest_pod": {"cpu": 64.0, "memory": "2Gi", "disk": "0"}})
        self.assertExit(result)
        self.assertEqual(self.instances(), [])
        self.assertEqual(self.api.requests("POST", r"/v3/machines:invite"), [])
        # control: the same request with a pod that fits launches
        self.assertExit(self.launch(event_id=102))
        self.assertEqual(len(self.instances()), 2)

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


class MachineIdle(V3Case):
    """``machine.idle`` terminates only what this handler launched."""

    def foreign(self, tags: list[dict[str, str]]) -> str:
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        spec: dict[str, Any] = {"ImageId": ami, "MinCount": 1, "MaxCount": 1}
        if tags:
            spec["TagSpecifications"] = [{"ResourceType": "instance", "Tags": tags}]
        return self.ec2.run_instances(**spec)["Instances"][0]["InstanceId"]

    def test_drains_terminates_and_removes_an_instance_it_launched(self) -> None:
        mine = self.launched()
        result = self.idle(mine)
        self.assertExit(result)
        self.assertNoSecrets(result)
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))
        paths = self.api.paths()
        drain = [i for i, p in enumerate(paths) if p.endswith(":drain")]
        remove = [i for i, p in enumerate(paths) if p.startswith("DELETE /v3/machines/")]
        self.assertEqual((len(drain), len(remove)), (1, 1), paths)
        self.assertLess(drain[0], remove[0], "the machine is removed after it is drained")
        self.assertEqual(self.api.requests("POST", ":drain")[0].json(), {"timeout": 600000})
        self.assertEqual(self.api.requests("DELETE", r"/v3/machines/")[0].query, {})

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
                self.assertEqual(self.api.requests("DELETE", r"/v3/machines/"), [], what)
        # no instance named in the event at all
        self.assertExit(self.idle(""))
        self.assertEqual(self.api.requests("POST", ":drain"), [])
        # control: the one it launched is taken
        mine = self.launched()
        self.assertExit(self.idle(mine, event_id=201))
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))

    def test_a_drain_the_cluster_undoes_keeps_the_instance(self) -> None:
        mine = self.launched()
        self.fake.on("POST", f"/v3/machines/{MACHINE}:drain", ok(
            {"machine_id": MACHINE, "state": "failed", "reason": "unsafe",
             "message": "evacuation is unsafe: 1 pod has no other room"}))
        result = self.idle(mine)
        self.assertExit(result)
        self.assertEqual(self.state_of(mine), "running", "a machine whose drain failed must keep its host")
        self.assertEqual(self.api.requests("DELETE", r"/v3/machines/"), [])

    def test_the_run_can_be_repeated_after_it_finished(self) -> None:
        mine = self.launched()
        self.assertExit(self.idle(mine))
        # the redelivery: the machine is gone (drain: 404), the instance already terminating
        self.fake.on("POST", f"/v3/machines/{MACHINE}:drain", api_error(404, "not_found", "no machine"))
        again = self.idle(mine)
        self.assertExit(again)
        self.assertNoSecrets(again)
        self.assertIn(self.state_of(mine), ("shutting-down", "terminated"))


class Vms002Observations:
    """VMS-002: the handler holds no machine bounds. One method per group of sentences of the
    record's pass criteria. Run twice, below: plain, and with ``MIN_MACHINES=5`` and
    ``MAX_MACHINES=1`` in the handler's environment, which must change none of the results."""

    INSTANCE_TYPES = FIRST_TYPE_FIRST

    def launches(self) -> int:
        return self.aws.count("RunInstances")  # type: ignore[attr-defined,no-any-return]

    def test_a_floor_event_launches_needed_instances_of_the_first_type(self: Any) -> None:
        result = self.deliver(floor(needed=2, room=5, shortage_id="sh-floor"), event_id=301)
        found = self.instances()
        self.assertEqual(
            len(found), 2, "VMS-002 'a floor event with needed 2 and room 5 launches two instances'\n" + result.err)
        self.assertEqual(
            {i["InstanceType"] for i in found}, {"m5.2xlarge"},
            "VMS-002 'two instances of the first configured type' (the first is m5.2xlarge, the smallest is m5.xlarge)")
        # redelivery
        self.deliver(floor(needed=2, room=5, shortage_id="sh-floor"), event_id=301)
        self.assertEqual(len(self.instances()), 2, "VMS-002 'delivering the floor event a second time leaves the instance count unchanged'")
        self.assertEqual(self.launches(), 1, "VMS-002 the redelivered floor event called RunInstances again")

    def test_a_pending_event_with_room_1_launches_one(self: Any) -> None:
        data = pending(room=1, cpu=10.0, shortage_id="sh-r1")
        result = self.deliver(data, event_id=311)
        self.assertEqual(
            len(self.instances()), 1,
            "VMS-002 'a pending event whose requested needs three machines with room 1 launches one'\n" + result.err)
        invite = self.api.requests("POST", r"/v3/machines:invite")[0].json()
        self.assertEqual(invite["max_uses"], 1, "VMS-002 the invite is sized to the one machine launched")
        self.deliver(data, event_id=311)
        self.assertEqual(len(self.instances()), 1, "VMS-002 'delivering the pending event a second time leaves the instance count unchanged'")
        self.assertEqual(self.launches(), 1, "VMS-002 the redelivered pending event called RunInstances again")

    def test_a_pending_event_with_room_0_launches_none(self: Any) -> None:
        data = pending(room=0, cpu=10.0, shortage_id="sh-r0")
        result = self.deliver(data, event_id=321)
        self.assertEqual(
            self.instances(), [],
            "VMS-002 'the same event with room 0 launches none'\n" + result.err)
        self.assertEqual(self.launches(), 0, "VMS-002 'room 0 launches none': RunInstances was called")
        self.assertEqual(self.api.requests("POST", r"/v3/machines:invite"), [], "VMS-002 an invite was issued at room 0")
        # control: the same request with room 3 launches, so the zero above is the room and not the set-up
        self.deliver(pending(room=3, cpu=10.0, shortage_id="sh-r0c"), event_id=322)
        self.assertEqual(len(self.instances()), 3, "VMS-002 control: the same request with room 3 launches three")

    def test_room_less_the_launches_that_have_not_joined_bounds_a_pending_event(self: Any) -> None:
        # two launches of this handler, which have not joined (the stub lists no machine for them)
        self.deliver(pending(room=10, cpu=7.0, shortage_id="sh-first"), event_id=331)
        before = {i["InstanceId"] for i in self.instances()}
        self.assertEqual(len(before), 2, "set-up: the first event launched two instances")
        # the request now needs six machines, room is 4, two launches have not joined
        data = pending(room=4, cpu=21.0, shortage_id="sh-second")
        result = self.deliver(data, event_id=332)
        new = {i["InstanceId"] for i in self.instances()} - before
        self.assertLessEqual(
            len(new), 2,
            "VMS-002 'a pending event with room 4 while two launches of this handler have not joined launches at "
            "most two'\n" + result.err)
        # not just zero: the handler still launches what the room leaves
        self.assertEqual(len(new), 2, "VMS-002 the request needs six machines and room 4 less 2 leaves two\n" + result.err)
        self.deliver(data, event_id=332)
        self.assertEqual(
            len({i["InstanceId"] for i in self.instances()}), 4,
            "VMS-002 'delivering the pending event a second time leaves the instance count unchanged'")
        self.assertEqual(self.launches(), 2, "VMS-002 the redelivered pending event called RunInstances again")

    def test_control_room_3_launches_the_three_machines_the_request_needs(self: Any) -> None:
        data = pending(room=3, cpu=10.0, shortage_id="sh-r3")
        result = self.deliver(data, event_id=341)
        self.assertEqual(
            len(self.instances()), 3,
            "VMS-002 control: 'a pending event with room 3 whose request needs three machines launches three'\n"
            + result.err)
        self.deliver(data, event_id=341)
        self.assertEqual(len(self.instances()), 3, "VMS-002 'delivering the pending event a second time leaves the instance count unchanged'")

    def test_idle_for_its_own_instance_drains_terminates_and_removes_it(self: Any) -> None:
        mine = self.launched()
        result = self.idle(mine)
        self.assertExit(result)
        self.assertIn(
            self.state_of(mine), ("shutting-down", "terminated"),
            "VMS-002 'a machine.idle event for an instance the handler launched ... terminates' it")
        self.assertEqual(self.aws.count("TerminateInstances"), 1, "VMS-002 terminates the instance once")
        paths = self.api.paths()
        drain = [i for i, p in enumerate(paths) if p.endswith(":drain")]
        remove = [i for i, p in enumerate(paths) if p.startswith("DELETE /v3/machines/")]
        self.assertEqual((len(drain), len(remove)), (1, 1), f"VMS-002 'drains ... and removes it': {paths}")
        self.assertLess(drain[0], remove[0], "VMS-002 the machine is removed after it is drained")

    def test_idle_with_a_conflicting_drain_keeps_the_instance_and_sends_no_removal(self: Any) -> None:
        mine = self.launched()
        self.fake.on("POST", f"/v3/machines/{MACHINE}:drain", api_error(
            409, "conflict", "draining would leave fewer workers than the cluster's minimum"))
        result = self.idle(mine)
        self.assertExit(result)
        self.assertEqual(self.state_of(mine), "running",
                         "VMS-002 'when the stub's drain raises a conflict the instance keeps running'")
        self.assertEqual(self.aws.count("TerminateInstances"), 0, "VMS-002 TerminateInstances was called after a conflict")
        self.assertEqual(self.api.requests("DELETE", r"/v3/machines/"), [],
                         "VMS-002 '... and no removal is sent'")
        self.assertEqual(len(self.api.requests("POST", ":drain")), 1, "VMS-002 the drain was attempted")

    def test_a_repeated_floor_event_counts_launches_that_are_still_booting(self: Any) -> None:
        """Not a sentence of the record: what the handler does with a floor event that is
        delivered again, or repeated under a new id, while its instances are still booting."""
        self.deliver(floor(needed=2, room=5, shortage_id="sh-a"), event_id=351)
        booting = {i["InstanceId"] for i in self.instances()}
        self.assertEqual(len(booting), 2)
        # the same event again: recorded by its tag, nothing launched
        self.deliver(floor(needed=2, room=5, shortage_id="sh-a"), event_id=351)
        self.assertEqual({i["InstanceId"] for i in self.instances()}, booting, "the same floor event launched again")
        # the cluster repeats the floor event (a new id) and still sees no joining machine: the two
        # launches are not joined, so the handler launches the shortfall of ``needed`` only
        self.deliver(floor(needed=2, room=5, shortage_id="sh-b"), event_id=352)
        self.assertEqual({i["InstanceId"] for i in self.instances()}, booting,
                         "a repeated floor event launched again for machines that are still booting")
        # the two have enrolled and are joining: the cluster counts them in ``joining`` and in
        # ``needed``, so a floor event that still needs two launches two
        self.api.machines = [worker(f"00000000000000c{n}", i, "joining") for n, i in enumerate(sorted(booting))]
        self.deliver(floor(needed=2, room=5, joining=2, shortage_id="sh-c"), event_id=353)
        self.assertEqual(len(self.instances()), 4, "a floor event that still needs two launched fewer or more")


class Vms002(Vms002Observations, V3Case):
    pass


class Vms002WithBoundsInTheEnvironment(Vms002Observations, V3Case):
    """MIN_MACHINES and MAX_MACHINES are not read: every result above holds with them set."""

    ENV = {"MIN_MACHINES": "5", "MAX_MACHINES": "1"}


class AwsInfraHasNoBounds(unittest.TestCase):
    ARGS: dict[str, Any] = {
        "image": "ghcr.io/acme/nca-aws-handler:1.2.3", "subnets": {"us-east-1a": "subnet-0a1b2c3d"},
        "launch_template": "nca-worker",
    }

    def test_min_machines_and_max_machines_are_not_parameters(self) -> None:
        with self.assertRaises(TypeError, msg="VMS-002 'aws.infra(min_machines=1) raises TypeError'"):
            sdk_aws.infra(**self.ARGS, min_machines=1)  # type: ignore[call-arg]
        with self.assertRaises(TypeError, msg="VMS-002 aws.infra(max_machines=1) raises TypeError"):
            sdk_aws.infra(**self.ARGS, max_machines=1)  # type: ignore[call-arg]
        # control: the same call without them builds the job
        self.assertEqual(sdk_aws.infra(**self.ARGS).id, "aws")

    def test_the_job_has_neither_variable_in_env(self) -> None:
        job = sdk_aws.infra(**self.ARGS, efs="fs-0123456789abcdef0")
        for name in ("MIN_MACHINES", "MAX_MACHINES"):
            self.assertNotIn(name, dict(job.env), f"VMS-002 'the job aws.infra() returns has neither variable in env': {name}")
            self.assertNotIn(name, job.to_dict()["env"], f"VMS-002 the job's wire form has {name} in env")
        # control: the variables the job does carry
        self.assertIn("INSTANCE_TYPES", dict(job.env))


if __name__ == "__main__":
    unittest.main()
