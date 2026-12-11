"""COR-326, ``capacity.needed``: which instances the handler launches for a shortage, how many, where,
and when it launches nothing. The handler is run as a process, once per event, against moto (a fake
EC2 API) and the SDK's fake cluster. NOT verified against a real AWS account.

The oracle is the record and the plan, never the handler's own arithmetic: the plan's table of
instance types (``PLAN_TYPES``: t3.large 1.75 cores 7 GiB, m6i.xlarge 3.75 / 14.5, m6i.2xlarge
7.75 / 29.5) and the record's formula ``count = min(room, max(ceil(cpu / type cpu),
ceil(memory / type memory), 1))``. Every run is also compared with its row of the call table
(``Expect``): the exact AWS calls that change something and the exact cluster calls, and nothing
outside the allowed table.
"""

from __future__ import annotations

import base64
import unittest
from typing import Any

from .cor326_support import Cor326Case, Expect, capacity_event_data, product_defect

CAPACITY = "capacity.needed"
INVITE, CONFIRM = "POST /v2/machines:invite", "POST /v2/tokens/{id}:confirm"
LOOKUPS = {"DescribeInstances", "DescribeInstanceTypes", "DescribeSubnets"}
LAUNCH = Expect(writes=["RunInstances"], cluster=[INVITE, CONFIRM], reads=LOOKUPS)
NOTHING = Expect(writes=[], cluster=[], reads=set())
NO_FIT = Expect(writes=[], cluster=[], reads={"DescribeInstances", "DescribeInstanceTypes"})
PLAN = "t3.large,m6i.xlarge,m6i.2xlarge"
BOTH_ARCHITECTURES = "t3.large,t4g.large,m6i.xlarge,m6g.xlarge,m6i.2xlarge,m6g.2xlarge"


class CapacityCase(Cor326Case):
    def setUp(self) -> None:
        super().setUp()
        self.zones = self.network()  # {"us-east-1a": subnet, "us-east-1b": subnet}
        self.a, self.b = self.zones["us-east-1a"], self.zones["us-east-1b"]
        # The first subnet listed is the default one: it is NOT the one of zone a.
        self.config = {
            # largest first on purpose: the handler must pick the smallest that fits, not the first
            "INSTANCE_TYPES": "m6i.2xlarge,t3.large,m6i.xlarge", "SUBNETS": f"{self.b},{self.a}",
            "LAUNCH_TEMPLATE": self.launch_template(), "MAX_MACHINES": "20", "MIN_MACHINES": "2",
        }

    def shortage(self, event_id: int, expect: Expect, *, label: str = "", env: dict[str, str] | None = None,
                 **data: Any) -> Any:
        event = self.event(CAPACITY, capacity_event_data(**data), event_id=event_id)
        result = self.handle(event, expect, label=label or f"event {event_id}", **{**self.config, **(env or {})})
        self.assertExit(result)
        self.assertNoSecrets(result)
        return result

    def launched(self, event_id: int) -> list[dict[str, Any]]:
        found = self.ec2.describe_instances(Filters=[
            {"Name": "tag:nca-event", "Values": [str(event_id)]},
            {"Name": "instance-state-name", "Values": ["pending", "running"]}])
        return [i for r in found["Reservations"] for i in r["Instances"]]

    def launch(self, event_id: int, itype: str, count: int, *, label: str = "", env: dict[str, str] | None = None,
               **data: Any) -> Any:
        """A shortage that must boot ``count`` instances of ``itype`` in one RunInstances call, with
        the invite as user data; returns that call."""
        self.shortage(event_id, LAUNCH, label=label, env=env, **data)
        (run,) = self.aws.of("RunInstances")
        self.assertEqual((run.params["InstanceType"], run.params["MinCount"], run.params["MaxCount"]),
                         (itype, str(count), str(count)), label)
        found = self.launched(event_id)
        self.assertEqual([i["InstanceType"] for i in found], [itype] * count, label)
        invites = self.api.requests("POST", r"/v2/machines:invite")
        self.assertEqual([r.json()["max_uses"] for r in invites], [count], label)
        bootstrap = self.api.invites[-1]["bootstrap"]
        self.assertEqual(base64.b64decode(run.params["UserData"]).decode(), bootstrap, label)
        for instance in found:
            self.assertEqual(self.user_data(instance["InstanceId"]), bootstrap, label)
        return run


class InstanceType(CapacityCase):
    """The smallest type of ``INSTANCE_TYPES`` whose allocatable covers ``largest_pod``."""

    def test_the_records_three_pod_sizes_choose_the_plans_three_types(self) -> None:
        # (largest pod = the whole request, so the count is 1) record: "1.5 cores and 6Gi, 3.5 cores
        # and 12Gi, 7 cores and 28Gi choosing t3.large, m6i.xlarge and m6i.2xlarge".
        rows = [(1.5, "6Gi", "t3.large"), (3.5, "12Gi", "m6i.xlarge"), (7.0, "28Gi", "m6i.2xlarge")]
        for n, (cpu, memory, itype) in enumerate(rows):
            with self.subTest(pod=f"{cpu} cores {memory}"):
                pod = {"cpu": cpu, "memory": memory, "disk": "1Gi"}
                self.launch(100 + n, itype, 1, label=f"{cpu} cores {memory}", largest_pod=pod,
                            requested=dict(pod), pending_pods=1)

    def test_a_pod_larger_than_the_largest_type_of_the_table_launches_nothing(self) -> None:
        for n, (what, pod) in enumerate([
            ("8 cores: more than the 7.75 of m6i.2xlarge", {"cpu": 8.0, "memory": "1Gi", "disk": "0"}),
            ("64Gi: more than the 29.5 GiB of m6i.2xlarge", {"cpu": 1.0, "memory": "64Gi", "disk": "0"}),
        ]):
            with self.subTest(what):
                result = self.shortage(110 + n, NO_FIT, label=what, largest_pod=pod, requested=dict(pod))
                self.assertEqual(self.launched(110 + n), [])
                self.assertEqual(self.aws.count("RunInstances"), 0)
                # the handler says why it did nothing (the record names no other report: exit 0 means
                # "handled", and the shortage is emitted again after capacity_repeat)
                self.assertIn(str(110 + n), result.err, "the run left no line naming the event")
        # control: one configured type that is large enough launches it
        pod = {"cpu": 8.0, "memory": "1Gi", "disk": "0"}
        self.launch(112, "m6i.4xlarge", 1, label="control: m6i.4xlarge configured", largest_pod=pod,
                    requested=dict(pod), env={"INSTANCE_TYPES": "m6i.4xlarge"})

    def test_only_the_configured_types_are_considered(self) -> None:
        # t3.large is the smallest type of the plan's table but is not configured: m6i.xlarge is chosen
        pod = {"cpu": 1.5, "memory": "6Gi", "disk": "1Gi"}
        self.launch(120, "m6i.xlarge", 1, largest_pod=pod, requested=dict(pod), env={"INSTANCE_TYPES": "m6i.xlarge,m6i.2xlarge"})

    @product_defect("the handler estimates allocatable memory as 0.9 x RAM - 512Mi (6.7, 13.9, 28.3 GiB); the plan's "
                    "table says 7.0, 14.5, 29.5 GiB, so a pod the table fits gets a larger type or none")
    def test_a_pod_just_inside_each_row_of_the_plans_table_gets_that_row(self) -> None:
        # Sizes strictly inside the plan's approximate allocatable (cores and MiB: 7168, 14848, 30208).
        rows = [(1.75, "7000Mi", "t3.large"), (3.75, "14800Mi", "m6i.xlarge"), (7.75, "30000Mi", "m6i.2xlarge")]
        problems = []
        for n, (cpu, memory, itype) in enumerate(rows):
            pod = {"cpu": cpu, "memory": memory, "disk": "1Gi"}
            try:
                self.launch(130 + n, itype, 1, label=f"{cpu} cores {memory}", largest_pod=pod,
                            requested=dict(pod), pending_pods=1)
            except AssertionError as error:
                problems.append(f"{cpu} cores {memory} (the plan's table: {itype}): {str(error).splitlines()[0][:300]}")
        self.assertEqual(problems, [])


class Count(CapacityCase):
    """``count = min(room, max(ceil(cpu / type cpu), ceil(memory / type memory), 1))``, by the plan's table."""

    def test_cpu_bound_and_memory_bound_shortages_launch_the_stated_number_of_machines(self) -> None:
        small = {"cpu": 1.0, "memory": "2Gi", "disk": "1Gi"}  # t3.large: 1.75 cores, 7 GiB
        medium = {"cpu": 3.5, "memory": "12Gi", "disk": "1Gi"}  # m6i.xlarge: 3.75 cores, 14.5 GiB
        large = {"cpu": 7.0, "memory": "28Gi", "disk": "1Gi"}  # m6i.2xlarge: 7.75 cores, 29.5 GiB
        rows = [
            # label, type, count, largest pod, requested cpu, requested memory, (cpu quotient, memory quotient)
            ("t3.large cpu-bound: 6 cores 5Gi", "t3.large", 4, small, 6.0, "5Gi"),  # (4, 1)
            ("t3.large memory-bound: 1 core 16Gi", "t3.large", 3, small, 1.0, "16Gi"),  # (1, 3)
            ("m6i.xlarge cpu-bound: 10 cores 12Gi", "m6i.xlarge", 3, medium, 10.0, "12Gi"),  # (3, 1)
            ("m6i.xlarge memory-bound: 3.5 cores 40Gi", "m6i.xlarge", 3, medium, 3.5, "40Gi"),  # (1, 3)
            ("m6i.2xlarge cpu-bound: 20 cores 28Gi", "m6i.2xlarge", 3, large, 20.0, "28Gi"),  # (3, 1)
            ("m6i.2xlarge memory-bound: 7 cores 50Gi", "m6i.2xlarge", 2, large, 7.0, "50Gi"),  # (1, 2)
        ]
        for n, (label, itype, count, pod, cpu, memory) in enumerate(rows):
            with self.subTest(label):
                self.launch(200 + n, itype, count, label=label, largest_pod=pod,
                            requested={"cpu": cpu, "memory": memory, "disk": "1Gi"})

    def test_a_request_of_nothing_still_launches_one_machine(self) -> None:
        pod = {"cpu": 0.5, "memory": "1Gi", "disk": "0"}
        self.launch(210, "t3.large", 1, largest_pod=pod, requested={"cpu": 0.0, "memory": "0", "disk": "0"})

    def test_the_count_never_goes_above_the_room_up_to_max_machines(self) -> None:
        small = {"cpu": 1.0, "memory": "2Gi", "disk": "1Gi"}
        want = {"cpu": 14.0, "memory": "5Gi", "disk": "1Gi"}  # 8 t3.large by cpu
        # room 3 (17 of 20), room 1 (19 of 20); control: room 8 or more gives the 8 the formula states
        self.launch(220, "t3.large", 3, label="room 3", largest_pod=small, requested=want, machines=17)
        self.launch(221, "t3.large", 1, label="room 1", largest_pod=small, requested=want, machines=19)
        self.launch(222, "t3.large", 8, label="room 16: the formula", largest_pod=small, requested=want, machines=4)

    def test_nothing_is_launched_while_machines_join_or_when_the_maximum_is_reached(self) -> None:
        small = {"cpu": 1.0, "memory": "2Gi", "disk": "1Gi"}
        for n, (what, over) in enumerate([
            ("1 machine joining", {"joining": 1}),
            ("5 machines joining", {"joining": 5}),
            ("room 0: 20 of 20", {"machines": 20}),
            ("room < 0: 23 of 20", {"machines": 23}),
        ]):
            with self.subTest(what):
                self.shortage(230 + n, NOTHING, label=what, largest_pod=small, **over)
                self.assertEqual(self.launched(230 + n), [])
                self.assertEqual(self.aws.count("RunInstances"), 0)
        # control: nothing joining and room 1 launches
        self.launch(240, "t3.large", 1, label="control", largest_pod=small, machines=19, joining=0)


class Architecture(CapacityCase):
    def setUp(self) -> None:
        super().setUp()
        self.config["INSTANCE_TYPES"] = BOTH_ARCHITECTURES

    def test_a_shortage_that_names_arm64_launches_the_arm64_type_of_each_size(self) -> None:
        rows = [(1.5, "6Gi", "t4g.large"), (3.5, "12Gi", "m6g.xlarge"), (7.0, "28Gi", "m6g.2xlarge")]
        for n, (cpu, memory, itype) in enumerate(rows):
            with self.subTest(f"{cpu} cores {memory}"):
                pod = {"cpu": cpu, "memory": memory, "disk": "1Gi"}
                self.launch(300 + n, itype, 1, label=itype, largest_pod=pod, requested=dict(pod),
                            architectures=["arm64"])

    def test_amd64_gets_the_amd64_type_and_a_shortage_open_to_both_gets_the_smallest_of_either(self) -> None:
        pod = {"cpu": 3.5, "memory": "12Gi", "disk": "1Gi"}
        self.launch(310, "m6i.xlarge", 1, label="amd64", largest_pod=pod, requested=dict(pod), architectures=["amd64"])
        # an instance of either architecture (same size: t3.large and t4g.large are both 2 cores / 8 GiB)
        small = {"cpu": 1.5, "memory": "6Gi", "disk": "1Gi"}
        for n, architectures in enumerate([["amd64", "arm64"], []]):
            with self.subTest(architectures=architectures):
                self.shortage(311 + n, LAUNCH, label=str(architectures), largest_pod=small, requested=dict(small),
                              architectures=architectures)
                (run,) = self.aws.of("RunInstances")
                self.assertIn(run.params["InstanceType"], ("t3.large", "t4g.large"))

    def test_an_architecture_no_configured_type_runs_launches_nothing(self) -> None:
        pod = {"cpu": 1.0, "memory": "2Gi", "disk": "1Gi"}
        self.shortage(320, NO_FIT, label="riscv64", largest_pod=pod, requested=dict(pod), architectures=["riscv64"])
        self.assertEqual(self.launched(320), [])
        # an arm64 shortage with only amd64 types configured: nothing either
        self.shortage(321, NO_FIT, label="arm64 on amd64 types", largest_pod=pod, requested=dict(pod),
                      architectures=["arm64"], env={"INSTANCE_TYPES": PLAN})
        self.assertEqual(self.launched(321), [])


class Zone(CapacityCase):
    """The subnet of ``required_zone`` or else ``preferred_zone``; the first listed subnet when neither."""

    def run_zone(self, event_id: int, expect_subnet: str | None, expect_zone: str | None, **data: Any) -> None:
        self.launch(event_id, "t3.large", 1, label=str(data), largest_pod={"cpu": 1.0, "memory": "2Gi", "disk": "0"},
                    requested={"cpu": 1.0, "memory": "2Gi", "disk": "0"}, **data)
        (run,) = self.aws.of("RunInstances")
        self.assertEqual(run.params.get("SubnetId"), expect_subnet, data)
        (instance,) = self.launched(event_id)
        self.assertEqual(instance["Placement"]["AvailabilityZone"], expect_zone, data)

    def test_the_required_zone_wins_over_the_preferred_zone(self) -> None:
        self.run_zone(400, self.a, "us-east-1a", required_zone="us-east-1a", preferred_zone="us-east-1b")
        self.run_zone(401, self.b, "us-east-1b", required_zone="us-east-1b", preferred_zone="us-east-1a")

    def test_the_preferred_zone_is_used_without_a_required_zone(self) -> None:
        self.run_zone(410, self.a, "us-east-1a", preferred_zone="us-east-1a")
        self.run_zone(411, self.b, "us-east-1b", preferred_zone="us-east-1b")

    def test_neither_zone_launches_in_the_default_subnet_which_is_the_first_one_listed(self) -> None:
        self.run_zone(420, self.b, "us-east-1b")  # SUBNETS lists b before a
        # a preferred zone none of the subnets is in: preferred is a wish, the default subnet is used
        self.run_zone(421, self.b, "us-east-1b", preferred_zone="eu-west-1a")

    def test_a_required_zone_without_a_subnet_launches_nothing_and_asks_for_no_invite(self) -> None:
        pod = {"cpu": 1.0, "memory": "2Gi", "disk": "0"}
        self.shortage(430, Expect(writes=[], cluster=[], reads=LOOKUPS), label="required zone with no subnet",
                      largest_pod=pod, requested=dict(pod), required_zone="eu-west-1a", preferred_zone="us-east-1a")
        self.assertEqual(self.launched(430), [])
        self.assertEqual(self.api.requests("POST", r"/v2/machines:invite"), [])

    def test_without_configured_subnets_the_launch_template_chooses_the_network(self) -> None:
        pod = {"cpu": 1.0, "memory": "2Gi", "disk": "0"}
        self.shortage(440, Expect(writes=["RunInstances"], cluster=[INVITE, CONFIRM],
                                  reads={"DescribeInstances", "DescribeInstanceTypes"}),
                      label="no SUBNETS", largest_pod=pod, requested=dict(pod), preferred_zone="us-east-1a",
                      env={"SUBNETS": ""})
        (run,) = self.aws.of("RunInstances")
        self.assertNotIn("SubnetId", run.params)
        self.assertEqual(run.params["LaunchTemplate.LaunchTemplateName"], self.config["LAUNCH_TEMPLATE"])


if __name__ == "__main__":
    unittest.main()
