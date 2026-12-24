"""COR-326, idempotency through ``ClientToken``: a redelivered event, after a handler restart or a lost
reply, leaves one reservation (one volume) in EC2.

moto stores a ``ClientToken`` but does not deduplicate on it; real EC2 does (the same token with the
same parameters returns the first reservation, with other parameters it answers
``IdempotentParameterMismatch``). The suite's ``Wire`` implements that EC2 behaviour for
``RunInstances`` and ``CreateVolume`` (``twin=True``), so the token is the thing under test: the
redelivery is also run with the handler's own tag look-up blinded (EC2 is eventually consistent, a
look-up a moment after a launch may not see it), which leaves the token as the only defence.

Negative controls (decision 58d: inside the test, never a mutated build): the same redelivery through
a wire that drops the ``ClientToken`` creates a second reservation, and the assertion that fails
there is the one that passes with the token.
"""

from __future__ import annotations

import unittest
from typing import Any

from .cor326_support import Cor326Case, Expect, VolumeCase326, capacity_event_data, lookup_filter, product_defect

CAPACITY = "capacity.needed"
INVITE, CONFIRM = "POST /v3/machines:invite", "POST /v3/tokens/{id}:confirm"
READY = "POST /v3/volumes/{id}:done"
LAUNCH = Expect(writes=["RunInstances"], cluster=[INVITE, CONFIRM])
NOTHING_MORE = Expect(writes=[], cluster=[], reads={"DescribeInstances"})


class InstanceToken(Cor326Case):
    def setUp(self) -> None:
        super().setUp()
        zones = self.network()
        self.config = {"NCA_AWS_TYPES": "t3.large,m6i.xlarge", "NCA_AWS_SUBNETS": ",".join(zones.values()),
                       "NCA_AWS_LAUNCH_TEMPLATE": self.launch_template(), "NCA_AWS_SECURITY_GROUPS": self.security_group()}
        # 3 cores wanted of 1.75 per t3.large: two instances in one RunInstances call
        self.shortage = capacity_event_data(requested={"cpu": 3.0, "memory": "4Gi", "disk": "1Gi"},
                                            largest_pod={"cpu": 1.0, "memory": "2Gi", "disk": "1Gi"})

    def deliver(self, event_id: int, expect: Expect | None = LAUNCH, **env: str) -> Any:
        result = self.handle(self.event(CAPACITY, {**self.shortage, "shortage_id": f"sh-{event_id}"}, event_id=event_id), expect,
                             label=f"capacity.needed event {event_id}", **{**self.config, **env})
        self.assertNoSecrets(result)
        return result

    def tokens(self) -> list[str]:
        """The ClientToken of every RunInstances call in the last run."""
        return [c.params["ClientToken"] for c in self.merged() if c.name == "RunInstances"]

    def blind_lookup(self) -> None:
        """The handler's tag look-up of this event's instances sees nothing (eventual consistency)."""
        self.aws.blind("DescribeInstances", lookup_filter)

    # -- the token's value ---------------------------------------------------------------------

    @product_defect("RunInstances carries ClientToken nca-<hash of cluster, type and subnet>-<event id> (launch.py); "
                    "the record and the plan's example say nca-<event id>")
    def test_the_token_is_nca_dash_the_event_id(self) -> None:
        self.assertExit(self.deliver(4711))
        (token,) = self.tokens()
        self.assertEqual(token, "nca-4711")

    def test_the_token_is_a_valid_ec2_token_made_from_the_event_id_and_differs_between_events(self) -> None:
        # What holds whichever way the cluster id is or is not part of the token: ASCII, at most 64
        # characters (EC2's limit), the event id in it, and two events never share one.
        seen = []
        for event_id in (7, 4711, 2**40):
            self.assertExit(self.deliver(event_id))
            (token,) = self.tokens()
            self.assertTrue(token.isascii() and 0 < len(token) <= 64, token)
            self.assertTrue(token.startswith("nca-") and token.endswith(str(event_id)), token)
            seen.append(token)
        self.assertEqual(len(set(seen)), 3, seen)
        self.assertEqual(len(self.reservations()), 3, "each event launches its own reservation")
        self.assertEqual(len(self.instances()), 6)

    # -- redelivery -----------------------------------------------------------------------------

    def test_the_same_event_redelivered_sends_the_same_token_after_a_restart_and_ec2_holds_one_reservation(self) -> None:
        self.assertExit(self.deliver(7001))
        (first,) = self.tokens()
        reservations = self.reservations()
        self.assertEqual(len(reservations), 1)
        self.assertEqual(len(reservations[0]), 2)  # two instances, one RunInstances call, one reservation
        # The handler process of the first delivery has exited. Another process gets the same event
        # and its look-up does not see the instances yet. Its launch carries a new invite, so other
        # parameters under the same token: EC2 refuses it, the handler reads that as "already launched".
        self.blind_lookup()
        self.assertExit(self.deliver(7001))
        (second,) = self.tokens()
        self.assertEqual(second, first, "a redelivered event must send the same ClientToken")
        (run,) = self.aws.of("RunInstances")
        self.assertEqual((run.status, run.error), (400, "IdempotentParameterMismatch"))
        self.assertEqual(self.reservations(), reservations, "EC2 must still hold exactly the first reservation")

    def test_without_the_token_the_same_redelivery_creates_a_second_reservation(self) -> None:
        """The negative control of the previous test: the assertion that passes there fails here."""
        self.assertExit(self.deliver(7002))
        self.blind_lookup()
        self.aws.strip.add("RunInstances")  # a client wrapper that drops the token
        self.assertExit(self.deliver(7002))
        (run,) = self.aws.of("RunInstances")
        self.assertEqual(run.status, 200)
        self.assertFalse(run.replayed)
        with self.assertRaises(AssertionError):
            self.assertEqual(len(self.reservations()), 1)  # the assertion of the test above
        self.assertEqual(len(self.reservations()), 2)  # two reservations: four instances for one event
        self.assertEqual(len(self.instances()), 4)

    # -- a lost reply -----------------------------------------------------------------------------

    def test_a_lost_reply_is_retried_with_the_same_token_and_creates_one_reservation(self) -> None:
        self.aws.lose_reply("RunInstances", times=1)
        self.assertExit(self.deliver(7030, Expect(writes=["RunInstances", "RunInstances"], cluster=[INVITE, CONFIRM])))
        sent = self.aws.of("RunInstances")
        self.assertEqual(len(sent), 2, "the SDK's own retry is the second call")
        self.assertEqual(sent[0].params["ClientToken"], sent[1].params["ClientToken"])
        self.assertEqual(sent[0].params["UserData"], sent[1].params["UserData"])
        self.assertEqual((sent[0].replayed, sent[1].replayed), (False, True),
                         "EC2 answered the retry with the first reservation")
        self.assertEqual(len(self.reservations()), 1)
        self.assertEqual(len(self.instances()), 2)

    def test_without_the_token_a_lost_reply_creates_a_second_reservation(self) -> None:
        """The negative control of the previous test."""
        self.aws.strip.add("RunInstances")
        self.aws.lose_reply("RunInstances", times=1)
        self.assertExit(self.deliver(7031, Expect(writes=["RunInstances", "RunInstances"], cluster=[INVITE, CONFIRM])))
        with self.assertRaises(AssertionError):
            self.assertEqual(len(self.reservations()), 1)
        self.assertEqual(len(self.reservations()), 2)

    # -- a restart in the middle ------------------------------------------------------------------

    def test_a_handler_killed_after_ec2_launched_leaves_nothing_for_the_redelivery_to_do(self) -> None:
        killed = self.run_killed(self.event(CAPACITY, self.shortage, event_id=7040), kill_on="RunInstances",
                                 **self.config)
        self.assertNotEqual(killed.code, 0)
        self.assertEqual(len(self.reservations()), 1, "EC2 executed the call whose reply was lost")
        self.assertEqual(len(self.api.requests("POST", r"/v3/machines:invite")), 1)
        before = self.reservations()
        self.assertExit(self.deliver(7040, NOTHING_MORE))
        self.assertEqual(self.reservations(), before)
        self.assertEqual(self.aws.count("RunInstances"), 0, "the redelivery launched again")

    def test_a_handler_killed_before_the_launch_is_finished_by_the_redelivery(self) -> None:
        killed = self.run_killed(self.event(CAPACITY, self.shortage, event_id=7041), kill_on="RunInstances",
                                 executed=False, **self.config)
        self.assertNotEqual(killed.code, 0)
        self.assertEqual(self.reservations(), [], "the call never reached EC2")
        self.assertExit(self.deliver(7041))
        self.assertEqual(len(self.reservations()), 1)
        self.assertEqual(len(self.instances()), 2)


class VolumeToken(VolumeCase326):
    """``volume.create``: the token of CreateVolume, the same way."""

    CREATE = Expect(writes=["CreateVolume", "AttachVolume"], cluster=[READY])
    AGAIN = Expect(writes=["CreateVolume", "AttachVolume"], cluster=[READY])

    def create(self, event_id: int, expect: Expect | None = None, **over: Any) -> Any:
        result = self.volume_run("create", event_id=event_id, data=self.data(size="10Gi", **over),
                                 expect=expect or self.CREATE)
        self.assertNoSecrets(result)
        return result

    def tokens(self) -> list[str]:
        return [c.params["ClientToken"] for c in self.merged() if c.name == "CreateVolume"]

    def kill_create(self, event_id: int) -> str:
        """A handler killed when CreateVolume has been executed and its reply lost; returns the token it sent."""
        killed = self.run_killed(self.volume_event("create", self.data(size="10Gi"), event_id),
                                 kill_on="CreateVolume")
        self.assertNotEqual(killed.code, 0)
        (call,) = self.aws.of("CreateVolume")
        (volume,) = self.mine()
        self.assertEqual(self.attached_to(volume["VolumeId"]), [], "killed before the attach")
        return call.params["ClientToken"]

    def test_create_volume_carries_a_token_made_from_the_event_id_and_differs_between_events(self) -> None:
        seen = []
        for event_id, volume in ((8001, "v-00000000000000a1"), (8002, "v-00000000000000a2")):
            self.assertExit(self.create(event_id, volume_id=volume))
            (token,) = self.tokens()
            self.assertTrue(token.isascii() and 0 < len(token) <= 64 and token.endswith(str(event_id)), token)
            seen.append(token)
        self.assertEqual(len(set(seen)), 2, seen)
        self.assertEqual(len(self.mine()), 2)

    def test_a_restart_after_create_volume_ran_resumes_with_the_same_token_and_ec2_holds_one_volume(self) -> None:
        token = self.kill_create(8010)
        (volume,) = self.mine()
        self.aws.blind("DescribeVolumes", lookup_filter)  # the tag look-up does not see the new volume yet
        self.assertExit(self.create(8010, Expect(writes=["CreateVolume", "AttachVolume"], cluster=[READY])))
        (again,) = self.aws.of("CreateVolume")
        self.assertEqual(again.params["ClientToken"], token, "a redelivered event must send the same ClientToken")
        self.assertTrue(again.replayed, "EC2 must answer the repeated token with the volume it created")
        self.assertEqual([v["VolumeId"] for v in self.mine()], [volume["VolumeId"]])
        self.assertEqual(self.attached_to(volume["VolumeId"]), [self.instance])

    def test_without_the_token_the_same_restart_creates_a_second_volume(self) -> None:
        """The negative control of the previous test."""
        self.aws.strip.add("CreateVolume")
        self.kill_create(8011)
        self.aws.blind("DescribeVolumes", lookup_filter)
        self.assertExit(self.create(8011))
        with self.assertRaises(AssertionError):
            self.assertEqual(len(self.mine()), 1)
        self.assertEqual(len(self.mine()), 2)

    def test_a_lost_reply_of_create_volume_is_retried_with_the_same_token_and_creates_one_volume(self) -> None:
        self.aws.lose_reply("CreateVolume", times=1)
        result = self.create(8012, Expect(writes=["CreateVolume", "CreateVolume", "AttachVolume"], cluster=[READY]))
        self.assertExit(result)
        first, second = self.aws.of("CreateVolume")
        self.assertEqual(first.params["ClientToken"], second.params["ClientToken"])
        self.assertTrue(second.replayed)
        self.assertEqual(len(self.mine()), 1)

    def test_without_the_token_a_lost_reply_of_create_volume_creates_a_second_volume(self) -> None:
        """The negative control of the previous test."""
        self.aws.strip.add("CreateVolume")
        self.aws.lose_reply("CreateVolume", times=1)
        self.assertExit(self.create(8013, Expect(writes=["CreateVolume", "CreateVolume", "AttachVolume"], cluster=[READY])))
        with self.assertRaises(AssertionError):
            self.assertEqual(len(self.mine()), 1)
        self.assertEqual(len(self.mine()), 2)


if __name__ == "__main__":
    unittest.main()
