"""COR-326, ``machine.idle``: the order in which an idle machine is removed (drain, then terminate the
instance, then ``machines.remove``), what a failure of one step leaves undone, and what a
redelivery after a completed removal does. Against moto and the SDK's fake cluster. NOT verified
against a real AWS account.

The record: "nothing when machines are at MIN_MACHINES; drain, then terminate the instance, then
machines.remove; if drain raises the machine is left alone". The plan (machines/autoscaling.md):
"the handler calls machines.drain(id), terminates the instance, then calls machines.remove(id)".
The order is asserted from one merged, time-ordered log of the EC2 calls and the cluster API calls,
and from the state of the instance at the moment the cluster receives each call.
"""

from __future__ import annotations

import unittest
from typing import Any

from .cor326_support import Cor326Case, Expect
from .harness import api_error, ok

IDLE = "machine.idle"
MACHINE = "00000000000000b1"
DRAIN = "POST /v2/machines/{id}:drain"
REMOVE = "DELETE /v2/machines/{id}"
TERMINATE = "TerminateInstances"
GONE = ("shutting-down", "terminated")
DONE = Expect(writes=[TERMINATE], cluster=[DRAIN, REMOVE], reads={"DescribeInstances"})
LEFT_ALONE = Expect(writes=[], cluster=[DRAIN], reads={"DescribeInstances"})
UNTOUCHED = Expect(writes=[], cluster=[], reads={"DescribeInstances"})


class IdleCase(Cor326Case):
    def idle(self, instance: str | None, *, machines: int = 3, event_id: int = 200, expect: Expect | None = None,
             label: str = "", **env: str) -> Any:
        data = {"machine_id": MACHINE, "instance_id": instance, "instance_type": "m6i.xlarge", "zone": "us-east-1a",
                "idle_since": "2026-12-09T10:20:00Z", "pods": 0, "labels": {}, "machines": machines}
        result = self.handle(self.event(IDLE, data, event_id=event_id, machine_id=MACHINE), expect,
                             label=label or f"machine.idle event {event_id}", **env)
        self.assertNoSecrets(result)
        return result

    def watch_states(self, instance: str) -> dict[str, str]:
        """Makes the fake cluster note the instance's state in EC2 at the moment each call arrives."""
        seen: dict[str, str] = {}

        def drain(request: Any) -> Any:
            seen["at drain"] = self.instance_state(instance)
            return {"machine_id": MACHINE, "state": "completed", "message": None}

        def remove(request: Any) -> Any:
            seen["at remove"] = self.instance_state(instance)
            return {"removed": True}

        self.fake.on("POST", f"/v2/machines/{MACHINE}:drain", drain)
        self.fake.on("DELETE", f"/v2/machines/{MACHINE}", remove)
        return seen


class Order(IdleCase):
    def test_the_machine_is_drained_then_the_instance_terminated_then_the_machine_removed(self) -> None:
        instance = self.tagged_instance()
        seen = self.watch_states(instance)
        result = self.idle(instance, expect=DONE)
        self.assertExit(result)
        # one merged, time-ordered log: the three steps, in this order and no other
        self.assertEqual(self.writes_and_answers(), [DRAIN, TERMINATE, REMOVE])
        self.order(DRAIN, TERMINATE, REMOVE)
        # what the instance was when the cluster received each call: terminate had not happened at the
        # drain and had been executed when the remove arrived
        self.assertEqual(seen["at drain"], "running")
        self.assertIn(seen["at remove"], GONE)
        self.assertIn(self.instance_state(instance), GONE)
        # arguments
        (terminate,) = self.aws.of(TERMINATE)
        self.assertEqual({v for k, v in terminate.params.items() if k.startswith("InstanceId.")}, {instance})
        drain = next(c for c in self.merged() if c.name == DRAIN)
        self.assertEqual(drain.params, {"timeout": 600000})
        remove = next(c for c in self.merged() if c.name == REMOVE)
        self.assertEqual(remove.params, {})
        self.assertEqual(self.api.requests("DELETE", r"/v2/machines/")[0].query, {}, "no force")
        # negative control: the order checks above do fail for the reverse order (remove, then terminate)
        with self.assertRaises(AssertionError):
            self.order(DRAIN, REMOVE, TERMINATE)
        self.assertNotEqual(self.writes_and_answers(), [DRAIN, REMOVE, TERMINATE])

    def test_at_the_minimum_nothing_is_done_and_one_above_it_the_machine_goes(self) -> None:
        instance = self.tagged_instance()
        self.assertExit(self.idle(instance, machines=3, expect=Expect(writes=[], cluster=[], reads=set()),
                                  label="3 machines, minimum 3", MIN_MACHINES="3"))
        self.assertEqual(self.instance_state(instance), "running")
        self.assertExit(self.idle(instance, machines=2, expect=Expect(writes=[], cluster=[], reads=set()),
                                  label="2 machines, minimum 3", MIN_MACHINES="3"))
        self.assertEqual(self.instance_state(instance), "running")
        # control: one above the minimum
        self.assertExit(self.idle(instance, machines=4, event_id=201, expect=DONE, label="4 machines, minimum 3",
                                  MIN_MACHINES="3"))
        self.assertIn(self.instance_state(instance), GONE)


class FailureOfAStep(IdleCase):
    """A failure of one step leaves the next ones undone."""

    def test_a_drain_that_raises_leaves_the_machine_and_the_instance_alone(self) -> None:
        for n, (what, answer, exit_code_zero) in enumerate([
            ("evacuation unsafe: the drain answers failed", ok({"machine_id": MACHINE, "state": "failed", "reason": "unsafe",
                                                               "message": "evacuation is unsafe: 1 pod has no other room"}), True),
            ("the drain timed out", ok({"machine_id": MACHINE, "state": "failed", "reason": "timeout",
                                        "message": "timed out"}), True),
            ("409 conflict: a local persistent volume", api_error(409, "conflict", "machine holds volume db/data"), True),
            ("403 forbidden", api_error(403, "forbidden", "key lacks scope"), False),
        ]):
            with self.subTest(what):
                instance = self.tagged_instance()
                self.fake.on("POST", f"/v2/machines/{MACHINE}:drain", answer)
                result = self.idle(instance, event_id=210 + n, expect=LEFT_ALONE, label=what)
                self.assertEqual(self.instance_state(instance), "running", what)
                self.assertEqual(self.aws.count(TERMINATE), 0, what)
                self.assertEqual(self.api.requests("DELETE", r"/v2/machines/"), [], what)
                if exit_code_zero:
                    self.assertExit(result)

    def test_a_terminate_that_fails_leaves_the_machine_in_the_cluster_and_the_redelivery_finishes(self) -> None:
        for n, (what, status, code, env) in enumerate([
            ("a permanent refusal", 403, "UnauthorizedOperation", {}),
            ("a transient one", 503, "RequestLimitExceeded", {"AWS_MAX_ATTEMPTS": "1"}),
        ]):
            with self.subTest(what):
                instance = self.tagged_instance()
                self.aws.rules.clear()
                self.aws.fail(TERMINATE, code, status=status, message="refused by the test")
                failed = self.idle(instance, event_id=220 + n, expect=Expect(writes=[TERMINATE], cluster=[DRAIN],
                                                                              reads={"DescribeInstances"}),
                                   label=f"{what}: terminate fails", **env)
                self.assertNotEqual(failed.code, 0, "the cluster must run the event again")
                self.assertEqual(self.instance_state(instance), "running")
                self.assertEqual(self.api.requests("DELETE", r"/v2/machines/"), [], "removed a machine whose host is alive")
                # the failure is over: the redelivery of the same event finishes the removal
                self.aws.rules.clear()
                self.assertExit(self.idle(instance, event_id=220 + n, expect=DONE, label=f"{what}: redelivery"))
                self.assertIn(self.instance_state(instance), GONE)

    def test_a_remove_that_fails_after_the_terminate_is_finished_by_the_redelivery(self) -> None:
        instance = self.tagged_instance()
        self.fake.on("DELETE", f"/v2/machines/{MACHINE}", api_error(409, "conflict", "machine still holds pods"), ok({"removed": True}))
        failed = self.idle(instance, event_id=230, expect=DONE, label="remove refused")
        self.assertNotEqual(failed.code, 0)
        self.assertIn(self.instance_state(instance), GONE)
        again = self.idle(instance, event_id=230, expect=DONE, label="redelivery")
        self.assertExit(again)
        self.assertEqual(self.fake.attempts("DELETE", f"/v2/machines/{MACHINE}"), 2)

    def test_a_handler_killed_between_the_terminate_and_the_remove_is_finished_by_the_redelivery(self) -> None:
        instance = self.tagged_instance()
        data = {"machine_id": MACHINE, "instance_id": instance, "instance_type": "m6i.xlarge", "zone": "us-east-1a",
                "idle_since": "2026-12-09T10:20:00Z", "pods": 0, "labels": {}, "machines": 3}
        killed = self.run_killed(self.event(IDLE, data, event_id=240, machine_id=MACHINE), kill_on=TERMINATE)
        self.assertNotEqual(killed.code, 0)
        self.assertEqual(self.writes_and_answers(), [DRAIN, TERMINATE], "the machine was removed before the reply came")
        self.assertIn(self.instance_state(instance), GONE)
        self.assertExit(self.idle(instance, event_id=240, expect=DONE, label="redelivery"))
        self.assertEqual(self.writes_and_answers(), [DRAIN, TERMINATE, REMOVE])


class Redelivery(IdleCase):
    def test_a_redelivered_event_after_a_completed_removal_changes_nothing(self) -> None:
        instance = self.tagged_instance()
        self.assertExit(self.idle(instance, event_id=250, expect=DONE, label="first delivery"))
        after_first = {i["InstanceId"]: i["State"]["Name"] for i in self.all_instances()}
        self.assertIn(after_first[instance], GONE)
        # The machine is gone from the cluster: the drain says 404 and the remove says "missing".
        self.fake.on("POST", f"/v2/machines/{MACHINE}:drain", api_error(404, "not_found", "no machine"))
        self.fake.on("DELETE", f"/v2/machines/{MACHINE}", ok({"removed": False}))
        again = self.idle(instance, event_id=250, expect=DONE, label="redelivery, machine gone from the cluster")
        self.assertExit(again)
        self.assertEqual({i["InstanceId"]: i["State"]["Name"] for i in self.all_instances()}, after_first)
        self.assertEqual(self.aws.count("RunInstances") + self.aws.count("CreateVolume"), 0)
        # and a third time with the cluster's default answers (drain completed, remove removed)
        self.fake.on("POST", f"/v2/machines/{MACHINE}:drain", ok({"machine_id": MACHINE, "state": "completed", "message": None}))
        self.fake.on("DELETE", f"/v2/machines/{MACHINE}", ok({"removed": True}))
        self.assertExit(self.idle(instance, event_id=250, expect=DONE, label="third delivery"))
        self.assertEqual({i["InstanceId"]: i["State"]["Name"] for i in self.all_instances()}, after_first)

    def test_an_instance_the_handler_did_not_launch_or_cannot_find_is_never_terminated(self) -> None:
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        untagged = self.ec2.run_instances(ImageId=ami, MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
        other_cluster = self.tagged_instance(cluster="00000000-0000-0000-0000-000000000000")
        for n, (what, instance, expect) in enumerate([
            ("no tags", untagged, UNTOUCHED),
            ("another cluster's tag", other_cluster, UNTOUCHED),
            ("an instance id EC2 does not know", "i-0123456789abcdef0", UNTOUCHED),
            ("no instance id in the event", None, Expect(writes=[], cluster=[], reads=set())),
        ]):
            with self.subTest(what):
                self.assertExit(self.idle(instance, event_id=260 + n, expect=expect, label=what))
        self.assertEqual(self.instance_state(untagged), "running")
        self.assertEqual(self.instance_state(other_cluster), "running")


if __name__ == "__main__":
    unittest.main()
